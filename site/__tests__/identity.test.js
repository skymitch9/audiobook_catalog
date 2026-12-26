// @vitest-environment jsdom
// @vitest-environment-options { "url": "https://audiobooks.heygabi.ai/" }
//
// Feature: estate identity (v2, 2026-08-14) — live Firebase sessions.
//
// The v1 model (capture identity → sign out immediately → localStorage
// session, with a passphrase fallback) retired when the site was brought in
// line with estate auth. These tests pin the v2 contract:
//   - TRUTH is the Firebase Auth session; the ab_identity_* keys are a
//     synchronous MIRROR written only from auth state (marker ab_identity_live)
//   - a mirror row WITHOUT the marker is a legacy v1 capture: never wiped by
//     the auth listener, surfaced as session.legacy for the one-time upgrade
//   - sign-in KEEPS the session (no signOut after popup success)
//   - the passphrase paths (register/login/reset) no longer exist
//
// ⚠️ The URL override above matters twice: signInWithGoogle uses the popup
// path only off-localhost, and fb-env's IS_DEV_LANE must be false so col()
// resolves unsuffixed names in the profile-write assertions.

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import * as fc from 'fast-check';

// --- In-memory Firestore mock ---
let mockStore = {};

vi.mock('firebase/firestore', () => {
  return {
    doc: (db, collection, id) => ({ _path: `${collection}/${id}` }),
    getDoc: async (ref) => {
      const data = mockStore[ref._path];
      return {
        exists: () => !!data,
        data: () => data ? { ...data } : undefined,
      };
    },
    setDoc: async (ref, data) => {
      mockStore[ref._path] = { ...(mockStore[ref._path] || {}), ...data };
    },
    getFirestore: () => ({}),
    serverTimestamp: () => ({ _type: 'serverTimestamp' }),
  };
});

// --- Controllable Firebase Auth mock ---
// authCallback is the listener identity.js attaches; driving it simulates
// Firebase publishing auth state. signInWithPopupMock is per-test.
let authCallback = null;
const signOutSpy = vi.fn(async () => {});
const signInWithPopupMock = vi.fn();
const signInWithRedirectMock = vi.fn(async () => {});
const signInWithCustomTokenMock = vi.fn(async () => ({ user: { uid: 'uid-inherited' } }));

vi.mock('firebase/auth', () => {
  return {
    getAuth: () => ({ currentUser: null }),
    onAuthStateChanged: (auth, cb) => { authCallback = cb; return () => {}; },
    signInWithPopup: (...args) => signInWithPopupMock(...args),
    signInWithRedirect: (...args) => signInWithRedirectMock(...args),
    signInWithCustomToken: (...args) => signInWithCustomTokenMock(...args),
    getRedirectResult: async () => null,
    GoogleAuthProvider: class GoogleAuthProvider {},
    signOut: (...args) => signOutSpy(...args),
  };
});

import {
  validateDisplayName, getSession, logout, isAdmin, slugifyName,
  signInWithGoogle, signOutGoogle, handleRedirectResult, renderIdentityBar,
  getEstateStatus, isEstateApproved, renderDevSiteLink,
  getLiveUser, getIdToken, getSiteRole, isSiteAdmin, isSiteModerator,
  resolveAdmin, whenAdmin, resolveSiteAccess, SITE_ME_URL,
  publishEstateSession, inheritEstateSession, startEstateSso, viewAsOptions, shelfDoorAllows,
} from '../identity.js';

const fakeApp = {};

function setLegacyMirror(name, method = 'google', email = '') {
  localStorage.setItem('ab_identity_name', name);
  localStorage.setItem('ab_identity_session', 'active');
  localStorage.setItem('ab_identity_method', method);
  if (email) localStorage.setItem('ab_identity_email', email);
  // no ab_identity_live marker — that is what makes it legacy
}

/**
 * A mirror row that LOOKS fully signed in — marker and all. Used by the admin
 * tests to prove the mirror is not consulted: everything a devtools edit could
 * write is here, and it still grants nothing.
 */
function setLiveMirror(name, email = '') {
  localStorage.setItem('ab_identity_name', name);
  localStorage.setItem('ab_identity_session', 'active');
  localStorage.setItem('ab_identity_method', 'google');
  localStorage.setItem('ab_identity_email', email);
  localStorage.setItem('ab_identity_live', '1');
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  // Also drops identity.js's module-level cached admin answer, which storage
  // clearing alone cannot reach — without this an admin resolved in one test
  // would leak into the next.
  logout();
  // NOT reset: authCallback. attachAuthMirror only ever subscribes once per
  // module load, so clearing the ref here would strand every later test that
  // drives the mirror listener.
  mockStore = {};
  signOutSpy.mockClear();
  signInWithPopupMock.mockReset();
  signInWithRedirectMock.mockClear();
});

describe('Input validation', () => {
  it('validateDisplayName returns true iff string length is between 2 and 20 inclusive', () => {
    fc.assert(
      fc.property(fc.string(), (s) => {
        const result = validateDisplayName(s);
        const expected = s.length >= 2 && s.length <= 20;
        expect(result).toBe(expected);
      }),
      { numRuns: 100 }
    );
  });

  it('validateDisplayName rejects non-string inputs', () => {
    const nonStrings = [null, undefined, 42, true, {}, []];
    for (const val of nonStrings) {
      expect(validateDisplayName(val)).toBe(false);
    }
  });

  it('slugifyName lowercases — the profile/review doc-id convention', () => {
    expect(slugifyName('Skylar')).toBe('skylar');
    expect(slugifyName('!Sky')).toBe('!sky');
  });
});

describe('Session mirror round-trip', () => {
  it('getSession() returns the display name after a mirror row is present', () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 2, maxLength: 20 }),
        (displayName) => {
          localStorage.setItem('ab_identity_name', displayName);
          localStorage.setItem('ab_identity_session', 'active');

          const session = getSession();
          expect(session).not.toBeNull();
          expect(session.displayName).toBe(displayName);
        }
      ),
      { numRuns: 100 }
    );
  });

  it('getSession() returns null after logout()', () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 2, maxLength: 20 }),
        (displayName) => {
          localStorage.setItem('ab_identity_name', displayName);
          localStorage.setItem('ab_identity_session', 'active');
          localStorage.setItem('ab_identity_live', '1');

          expect(getSession()).not.toBeNull();
          logout();
          expect(getSession()).toBeNull();
          // logout clears the live marker too — no half-cleared mirrors
          expect(localStorage.getItem('ab_identity_live')).toBeNull();
        }
      ),
      { numRuns: 100 }
    );
  });

  it('getSession() returns null when no session keys are set', () => {
    expect(getSession()).toBeNull();
  });

  it('getSession() returns null when session key is missing', () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 2, maxLength: 20 }),
        (displayName) => {
          localStorage.setItem('ab_identity_name', displayName);
          // ab_identity_session not set
          expect(getSession()).toBeNull();
        }
      ),
      { numRuns: 100 }
    );
  });
});

describe('Legacy detection — v1 captures vs live-backed mirrors', () => {
  it('a mirror without the live marker is a legacy session', () => {
    setLegacyMirror('OldTimer');
    const s = getSession();
    expect(s).not.toBeNull();
    expect(s.legacy).toBe(true);
  });

  it('a mirror with the live marker is not legacy', () => {
    localStorage.setItem('ab_identity_name', 'Fresh');
    localStorage.setItem('ab_identity_session', 'active');
    localStorage.setItem('ab_identity_live', '1');
    expect(getSession().legacy).toBe(false);
  });

  it('the dev-lane stub marker also counts as live', () => {
    localStorage.setItem('ab_identity_name', 'Stubbed');
    localStorage.setItem('ab_identity_session', 'active');
    localStorage.setItem('ab_identity_live', 'stub');
    expect(getSession().legacy).toBe(false);
  });
});

describe('Auth mirror — session state comes from onAuthStateChanged', () => {
  it('a published user writes the mirror with the live marker', async () => {
    await handleRedirectResult(fakeApp); // attaches the listener
    expect(authCallback).toBeTypeOf('function');

    authCallback({ displayName: 'Skylar', email: 'nbaslamking@gmail.com', photoURL: 'https://p/x.png' });

    const s = getSession();
    expect(s).not.toBeNull();
    expect(s.displayName).toBe('Skylar');
    expect(s.email).toBe('nbaslamking@gmail.com');
    expect(s.photoURL).toBe('https://p/x.png');
    expect(s.method).toBe('google');
    expect(s.legacy).toBe(false);
  });

  it('a user with no displayName falls back to email', async () => {
    await handleRedirectResult(fakeApp);
    authCallback({ displayName: '', email: 'plain@example.com', photoURL: '' });
    expect(getSession().displayName).toBe('plain@example.com');
  });

  it('a published null clears a live-backed mirror (signed out for real)', async () => {
    await handleRedirectResult(fakeApp);
    authCallback({ displayName: 'Skylar', email: 'e@x.com', photoURL: '' });
    expect(getSession()).not.toBeNull();

    authCallback(null);
    expect(getSession()).toBeNull();
  });

  it('⚠️ a published null NEVER wipes a legacy v1 capture', async () => {
    // The migration promise: Firebase reporting "no user" says nothing about
    // a v1 capture, which never had a live session behind it. Wiping it here
    // would silently strand a signed-in-looking person.
    setLegacyMirror('OldTimer', 'passphrase');
    await handleRedirectResult(fakeApp);

    authCallback(null);

    const s = getSession();
    expect(s).not.toBeNull();
    expect(s.displayName).toBe('OldTimer');
    expect(s.legacy).toBe(true);
  });
});

describe('signInWithGoogle — the session is KEPT', () => {
  it('popup success mirrors the user, writes the profile, and does NOT sign out', async () => {
    signInWithPopupMock.mockResolvedValue({
      user: { displayName: 'Skylar', email: 'nbaslamking@gmail.com', photoURL: 'https://p/x.png' },
    });

    const result = await signInWithGoogle(fakeApp);

    expect(result.success).toBe(true);
    expect(result.displayName).toBe('Skylar');
    // v1 signed out here on purpose; v2 must not — this is the inversion
    expect(signOutSpy).not.toHaveBeenCalled();

    const s = getSession();
    expect(s.displayName).toBe('Skylar');
    expect(s.legacy).toBe(false);

    // ensureProfile merge-write landed on the v1 doc id (slugified name),
    // so the returning account keeps its Community presence
    expect(mockStore['profiles/skylar']).toMatchObject({
      displayName: 'Skylar',
      photoURL: 'https://p/x.png',
    });
  });

  it('a closed popup is a cancellation, not an error state', async () => {
    signInWithPopupMock.mockRejectedValue({ code: 'auth/popup-closed-by-user' });
    const result = await signInWithGoogle(fakeApp);
    expect(result.success).toBe(false);
    expect(result.error).toBe('Sign-in cancelled.');
    expect(getSession()).toBeNull();
    expect(signInWithRedirectMock).not.toHaveBeenCalled();
  });

  it('popup-unavailable codes fall back to redirect; other errors do not', async () => {
    signInWithPopupMock.mockRejectedValue({ code: 'auth/popup-blocked' });
    const r1 = await signInWithGoogle(fakeApp);
    expect(signInWithRedirectMock).toHaveBeenCalledTimes(1);
    expect(r1.success).toBe(false);

    signInWithRedirectMock.mockClear();
    signInWithPopupMock.mockRejectedValue({ code: 'auth/network-request-failed' });
    const r2 = await signInWithGoogle(fakeApp);
    expect(signInWithRedirectMock).not.toHaveBeenCalled();
    expect(r2.success).toBe(false);
    expect(r2.error).toBe('Sign-in failed. Try again.');
  });
});

describe('signOutGoogle', () => {
  it('ends the Firebase session and clears the mirror', async () => {
    localStorage.setItem('ab_identity_name', 'Skylar');
    localStorage.setItem('ab_identity_session', 'active');
    localStorage.setItem('ab_identity_live', '1');

    await signOutGoogle(fakeApp);

    expect(signOutSpy).toHaveBeenCalled();
    expect(getSession()).toBeNull();
  });

  it('also clears a legacy session (absent-session signOut is a no-op)', async () => {
    setLegacyMirror('OldTimer', 'passphrase');
    await signOutGoogle(fakeApp);
    expect(getSession()).toBeNull();
  });

  it('⚠️ sweeps the ENTIRE ab_identity_* family — untagged v1 residue and unknown keys included', async () => {
    // The owner's attended pass, 2026-08-14: after a v2 sign-out, untagged
    // v1-shape keys were present (prod v1 shares this origin's localStorage
    // until promotion) and the UI rendered a signed-in "Skylar" over an empty
    // Firebase session. Sign-out must land in a truly signed-out UI whatever
    // residue any lane's code left behind.
    setLegacyMirror('Skylar', 'google', 'nbaslamking@gmail.com');
    localStorage.setItem('ab_identity_photo', 'https://p/x.png');
    localStorage.setItem('ab_identity_v1_extra', 'residue'); // a key v2 never wrote
    localStorage.setItem('guessGame_Skylar_streak', '7'); // NOT ours — must survive

    await signOutGoogle(fakeApp);

    expect(getSession()).toBeNull();
    for (let i = 0; i < localStorage.length; i++) {
      expect(localStorage.key(i).startsWith('ab_identity')).toBe(false);
    }
    expect(localStorage.getItem('guessGame_Skylar_streak')).toBe('7');
  });
});

describe('Residue robustness — the owner-found failure modes', () => {
  it('sign-in ALWAYS invokes the clean popup, whatever the mirror holds', async () => {
    // Residue may inform the UI; it must never block the flow.
    setLegacyMirror('Skylar', 'google', 'nbaslamking@gmail.com');
    localStorage.setItem('ab_identity_v1_extra', 'residue');
    signInWithPopupMock.mockResolvedValue({
      user: { displayName: 'Skylar', email: 'nbaslamking@gmail.com', photoURL: '' },
    });

    const result = await signInWithGoogle(fakeApp);

    expect(signInWithPopupMock).toHaveBeenCalledTimes(1);
    expect(result.success).toBe(true);
    // The write superseded the whole family: live-tagged, residue gone
    expect(getSession().legacy).toBe(false);
    expect(localStorage.getItem('ab_identity_v1_extra')).toBeNull();
    expect(localStorage.getItem('ab_identity_live')).toBe('1');
  });

  it('the mirror listener also supersedes residue when a live user is published', async () => {
    setLegacyMirror('Skylar', 'google');
    localStorage.setItem('ab_identity_v1_extra', 'residue');
    await handleRedirectResult(fakeApp);

    authCallback({ displayName: 'Skylar', email: 'nbaslamking@gmail.com', photoURL: '' });

    expect(localStorage.getItem('ab_identity_v1_extra')).toBeNull();
    expect(getSession().legacy).toBe(false);
  });

  it('the identity bar renders the legacy upgrade panel from the owner\'s exact state', () => {
    // mirror-without-tag + no live session: must NOT render as a plain
    // signed-in chip with no way forward.
    setLegacyMirror('Skylar', 'google', 'nbaslamking@gmail.com');

    const container = document.createElement('div');
    renderIdentityBar(container, {}, { app: fakeApp });

    expect(container.textContent).toContain('Skylar');
    expect(container.textContent).toContain('Legacy');
    const buttons = Array.from(container.querySelectorAll('button')).map((b) => b.textContent);
    expect(buttons.some((t) => t.includes('Sign in'))).toBe(true); // the Google upgrade
    expect(buttons.some((t) => t.includes('Logout'))).toBe(true);
  });

  it('a live-backed session renders WITHOUT the legacy affordances', () => {
    localStorage.setItem('ab_identity_name', 'Skylar');
    localStorage.setItem('ab_identity_session', 'active');
    localStorage.setItem('ab_identity_method', 'google');
    localStorage.setItem('ab_identity_live', '1');

    const container = document.createElement('div');
    renderIdentityBar(container, {}, { app: fakeApp });

    expect(container.textContent).toContain('Google');
    expect(container.textContent).not.toContain('Legacy');
  });
});

describe('Admin gate — the rules-enforced role, not a name (2026-08-16)', () => {
  // Until 2026-08-16, isAdmin() was:
  //     ADMIN_EMAILS.includes(email) || ADMIN_NAMES.includes(name)
  // reading the localStorage MIRROR, where ADMIN_NAMES was ['!Sky','Skylar'].
  // Anyone could rename their Google profile — or type one key into devtools —
  // and every admin gate on the site opened. It now answers from
  // site_roles/{uid}, the same doc firestore.rules enforces, plus an
  // email-only owner break-glass keyed on the LIVE token.
  const ADMIN_UID = 'tX912OtdBheUhIe4kLDsGuJwE3D2';
  const OWNER_EMAIL = 'nbaslamking@gmail.com';

  /** Drive one resolveAdmin() to completion by publishing an auth state. */
  function resolveWith(user, db = {}) {
    const p = resolveAdmin(db, fakeApp);
    authCallback(user);
    return p;
  }

  it('defaults to NOT admin before anything resolves — the honest default', () => {
    // The whole point of the sync/async split: an unresolved gate is closed.
    expect(isAdmin()).toBe(false);
  });

  it('grants admin for a site_roles doc saying admin, and isAdmin() then reads it', async () => {
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    expect(await resolveWith({ uid: ADMIN_UID, email: 'someone@example.com' })).toBe(true);
    expect(isAdmin()).toBe(true);
  });

  // ⚠️ THE REGRESSION TEST. This is the exact spoof the old code accepted.
  it('REJECTS a display name that used to be on ADMIN_NAMES', async () => {
    setLiveMirror('Skylar', 'attacker@example.com');
    // A real live session, a real uid — just no role doc.
    expect(await resolveWith({ uid: 'uid-attacker', displayName: 'Skylar', email: 'attacker@example.com' })).toBe(false);
    expect(isAdmin()).toBe(false);

    logout();
    setLiveMirror('!Sky', '');
    expect(await resolveWith({ uid: 'uid-attacker2', displayName: '!Sky', email: '' })).toBe(false);
    expect(isAdmin()).toBe(false);
  });

  it('ignores the localStorage mirror entirely — even an owner email in it', async () => {
    // The mirror is devtools-editable, so it proves nothing. Only the live
    // token's email can trip the break-glass.
    setLiveMirror('Skylar', OWNER_EMAIL);
    expect(await resolveWith({ uid: 'uid-attacker', displayName: 'Skylar', email: 'attacker@example.com' })).toBe(false);
  });

  it('honours the owner break-glass on the LIVE token email, with no role doc at all', async () => {
    // The incident case: site_roles empty/broken, owner still needs the page
    // that fixes site_roles.
    expect(mockStore[`site_roles/${ADMIN_UID}`]).toBeUndefined();
    expect(await resolveWith({ uid: ADMIN_UID, email: OWNER_EMAIL })).toBe(true);
  });

  it('is case- and whitespace-insensitive on the break-glass email', async () => {
    expect(await resolveWith({ uid: ADMIN_UID, email: '  NBaslamKing@Gmail.com ' })).toBe(true);
  });

  it('does not admit a near-miss break-glass email', async () => {
    expect(await resolveWith({ uid: 'uid-evil', email: 'nbaslamking@gmail.com.evil.com' })).toBe(false);
  });

  it('rejects a non-admin role, a missing role, and a signed-out session', async () => {
    mockStore['site_roles/uid-mod'] = { role: 'moderator' };
    expect(await resolveWith({ uid: 'uid-mod', email: 'mod@example.com' })).toBe(false);

    logout();
    expect(await resolveWith({ uid: 'uid-nobody', email: 'nobody@example.com' })).toBe(false);

    logout();
    expect(await resolveWith(null)).toBe(false);
  });

  it('rejects a legacy/stub mirror — a name with no live account behind it', async () => {
    // The dev-lane stub and v1 legacy captures both land here: getLiveUser
    // resolves null, so there is no uid to look a role up for.
    setLegacyMirror('Skylar', 'google', OWNER_EMAIL);
    expect(await resolveWith(null)).toBe(false);
  });

  it('FAILS CLOSED when the role read throws', async () => {
    // "We could not tell" must never render as admin.
    Object.defineProperty(mockStore, `site_roles/${ADMIN_UID}`, {
      configurable: true,
      get() { throw new Error('permission-denied'); },
    });
    expect(await resolveWith({ uid: ADMIN_UID, email: 'someone@example.com' })).toBe(false);
    expect(isAdmin()).toBe(false);
  });

  it('caches: N gates on a page cost ONE role read', async () => {
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    const first = resolveAdmin({}, fakeApp);
    const second = resolveAdmin({}, fakeApp);
    expect(second).toBe(first); // same in-flight promise, not a second read
    authCallback({ uid: ADMIN_UID, email: 'someone@example.com' });
    expect(await first).toBe(true);
    expect(await resolveAdmin({}, fakeApp)).toBe(true); // served from cache
  });

  it('logout() forgets the cached admin answer', async () => {
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    expect(await resolveWith({ uid: ADMIN_UID })).toBe(true);
    expect(isAdmin()).toBe(true);
    logout();
    expect(isAdmin()).toBe(false);
  });

  it('a sign-in by a different account drops the previous admin answer', async () => {
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    expect(await resolveWith({ uid: ADMIN_UID })).toBe(true);
    // mirrorUser() runs on every auth publication; a new person invalidates it
    signInWithPopupMock.mockResolvedValue({
      user: { uid: 'uid-other', displayName: 'Someone', email: 'other@example.com', photoURL: '' },
    });
    await signInWithGoogle(fakeApp);
    expect(isAdmin()).toBe(false);
  });

  it('whenAdmin runs its callback only for a confirmed admin', async () => {
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    const shown = vi.fn();
    const p1 = whenAdmin({}, fakeApp, shown);
    authCallback({ uid: ADMIN_UID });
    await p1;
    expect(shown).toHaveBeenCalledTimes(1);

    logout();
    const notShown = vi.fn();
    const p2 = whenAdmin({}, fakeApp, notShown);
    authCallback({ uid: 'uid-nobody' });
    await p2;
    expect(notShown).not.toHaveBeenCalled();
  });

  it('the client-side ADMIN_NAMES list is gone from the module', async () => {
    const mod = await import('../identity.js');
    expect(mod.ADMIN_NAMES).toBeUndefined();
    // ADMIN_EMAILS survives ONLY as the owner break-glass — email, never name.
    expect(mod.ADMIN_EMAILS).toEqual([OWNER_EMAIL]);
  });

  it('warns loudly if called with the retired isAdmin(session) signature', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    isAdmin({ displayName: 'Skylar', email: OWNER_EMAIL });
    expect(warn).toHaveBeenCalled();
    expect(String(warn.mock.calls[0][0])).toContain('isAdmin()');
    warn.mockRestore();
  });
});

describe('Estate approval gate — the dev-site link', () => {
  // Testing permission IS estate approval (heygabi.ai/admin) — the modal
  // shows "Dev site →" iff GET /api/estate/me answers status 'approved' for
  // a LIVE Firebase session. Everything else stays silent.
  //
  // The auth mock never has a currentUser, so liveUser() waits on
  // onAuthStateChanged — each getEstateStatus call registers a listener in
  // authCallback, and driving it simulates Firebase publishing the session.
  const ME_URL = 'https://auth.heygabi.ai/api/estate/me';

  function fakeUser(uid, token = 'live-id-token') {
    return { uid, getIdToken: async () => token };
  }

  function stubFetch(answer, ok = true) {
    const mock = vi.fn(async () => ({ ok, json: async () => answer }));
    vi.stubGlobal('fetch', mock);
    return mock;
  }

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('sends the ID token as a bearer to /api/estate/me and answers approved', async () => {
    const fetchMock = stubFetch({ status: 'approved', is_approver: false, visibility: ['audiobook'] });

    const p = isEstateApproved(fakeApp);
    authCallback(fakeUser('uid-approved'));

    expect(await p).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toBe(ME_URL);
    expect(opts.headers.Authorization).toBe('Bearer live-id-token');
  });

  it('pending, revoked and not-in-directory are all NOT approved', async () => {
    for (const status of ['pending', 'revoked', null]) {
      sessionStorage.clear();
      stubFetch({ status, is_approver: false, visibility: [] });
      const p = isEstateApproved(fakeApp);
      authCallback(fakeUser('uid-x'));
      expect(await p).toBe(false);
    }
  });

  it('no live session → null, and the endpoint is never even asked', async () => {
    const fetchMock = stubFetch({ status: 'approved' });
    const p = getEstateStatus(fakeApp);
    authCallback(null); // Firebase publishes "no user"
    expect(await p).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('a failed fetch answers null and is NOT cached — the next open retries', async () => {
    const failing = vi.fn(async () => { throw new TypeError('network down'); });
    vi.stubGlobal('fetch', failing);

    const p1 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-flaky'));
    expect(await p1).toBeNull();

    const p2 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-flaky'));
    expect(await p2).toBeNull();
    expect(failing).toHaveBeenCalledTimes(2); // no failure was cached

    // A non-OK response is likewise not an answer.
    stubFetch({ error: 'unauthenticated' }, false);
    const p3 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-flaky'));
    expect(await p3).toBeNull();
  });

  it('caches per uid in sessionStorage — one fetch per session, not per open', async () => {
    const fetchMock = stubFetch({ status: 'approved', is_approver: false, visibility: ['audiobook'] });

    const p1 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-cached'));
    expect((await p1).status).toBe('approved');

    const p2 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-cached'));
    expect((await p2).status).toBe('approved');

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem('ab_identity_estate_me_uid-cached')).toContain('approved');
  });

  it('logout() drops the cache alongside the mirror sweep', async () => {
    const fetchMock = stubFetch({ status: 'approved', is_approver: false, visibility: ['audiobook'] });
    const p1 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-out'));
    await p1;
    expect(sessionStorage.getItem('ab_identity_estate_me_uid-out')).not.toBeNull();

    logout();

    expect(sessionStorage.getItem('ab_identity_estate_me_uid-out')).toBeNull();
    const p2 = getEstateStatus(fakeApp);
    authCallback(fakeUser('uid-out'));
    await p2;
    expect(fetchMock).toHaveBeenCalledTimes(2); // refetched after sign-out
  });

  it('renderDevSiteLink renders a quiet /dev/ link for the approved only', async () => {
    stubFetch({ status: 'approved', is_approver: false, visibility: ['audiobook'] });
    const slot = document.createElement('div');
    renderDevSiteLink(slot, fakeApp);
    authCallback(fakeUser('uid-approved-dom'));
    await new Promise((r) => setTimeout(r, 0));

    const a = slot.querySelector('a');
    expect(a).not.toBeNull();
    expect(a.getAttribute('href')).toBe('/dev/');
    expect(a.textContent).toBe('Dev site →');
  });

  it('renderDevSiteLink leaves the slot empty for pending — silently', async () => {
    stubFetch({ status: 'pending', is_approver: false, visibility: ['audiobook'] });
    const slot = document.createElement('div');
    renderDevSiteLink(slot, fakeApp);
    authCallback(fakeUser('uid-pending-dom'));
    await new Promise((r) => setTimeout(r, 0));
    expect(slot.innerHTML).toBe('');
  });
});

describe('Site roles (rules-enforced admin) + getLiveUser', () => {
  const ADMIN_UID = 'tX912OtdBheUhIe4kLDsGuJwE3D2';

  it('getLiveUser resolves the live Firebase user once auth state publishes', async () => {
    const p = getLiveUser(fakeApp);
    authCallback({ uid: ADMIN_UID, displayName: 'Skylar', email: 'nbaslamking@gmail.com' });
    const user = await p;
    expect(user).toEqual({ uid: ADMIN_UID, email: 'nbaslamking@gmail.com', displayName: 'Skylar' });
  });

  it('getLiveUser resolves null for a signed-out (or legacy) session — no verifiable identity', async () => {
    const p = getLiveUser(fakeApp);
    authCallback(null);
    expect(await p).toBeNull();
  });

  // ======================================================================
  // ⚠️ getIdToken — the getter the reader page needs, added 2026-08-17
  // AFTER the bug its absence caused. Viewer phase 1b called
  // `user.getIdToken()` on getLiveUser()'s SNAPSHOT, which has no such
  // method: every signed-in reader got
  // `TypeError: user.getIdToken is not a function`, surfaced as
  // "The shelf did not answer" — an outage sentence for something that was
  // not an outage. Invisible to every test, because every test was the
  // signed-out half where the line never runs.
  // ======================================================================

  it('⚠️ getLiveUser deliberately answers a SNAPSHOT with no getIdToken', async () => {
    // This is the mismatch, pinned. Widening the snapshot to the live
    // Firebase User would "fix" the reader by undoing the reason the
    // snapshot exists — the live User must not travel to every caller.
    const p = getLiveUser(fakeApp);
    authCallback({ uid: ADMIN_UID, email: 'e@x.com', displayName: 'Skylar', getIdToken: async () => 'tok' });
    const user = await p;
    expect(user.uid).toBe(ADMIN_UID);
    expect(user.getIdToken).toBeUndefined();
  });

  it('getIdToken mints a token from the LIVE user, not from the snapshot', async () => {
    const p = getIdToken(fakeApp);
    authCallback({ uid: ADMIN_UID, getIdToken: async (force) => (force ? 'fresh' : 'cached') });
    expect(await p).toBe('cached');
  });

  it('forces a fresh token when asked — what a long read needs at open', async () => {
    const p = getIdToken(fakeApp, true);
    authCallback({ uid: ADMIN_UID, getIdToken: async (force) => (force ? 'fresh' : 'cached') });
    expect(await p).toBe('fresh');
  });

  it('⚠️ answers null rather than throwing when signed out', async () => {
    // A throw would be caught by the reader's OUTAGE branch and mislabelled
    // all over again. "Not signed in" is a state the caller words.
    const p = getIdToken(fakeApp);
    authCallback(null);
    expect(await p).toBeNull();
  });

  it('⚠️ answers null rather than throwing when the SDK refuses to refresh', async () => {
    const p = getIdToken(fakeApp);
    authCallback({ uid: ADMIN_UID, getIdToken: async () => { throw new Error('network'); } });
    expect(await p).toBeNull();
  });

  it('⚠️ survives a snapshot-shaped user instead of throwing the original bug', async () => {
    const p = getIdToken(fakeApp);
    authCallback({ uid: ADMIN_UID, email: 'e@x.com' }); // no getIdToken
    expect(await p).toBeNull();
  });

  it('getSiteRole reads the OWN site_roles doc — unsuffixed collection, keyed by uid', async () => {
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin', email: 'nbaslamking@gmail.com' };
    const p = getSiteRole({}, fakeApp);
    authCallback({ uid: ADMIN_UID });
    const role = await p;
    expect(role).toEqual({ uid: ADMIN_UID, role: 'admin', email: 'nbaslamking@gmail.com' });
  });

  it('getSiteRole returns null when no role doc exists, and isSiteAdmin follows it', async () => {
    const p1 = getSiteRole({}, fakeApp);
    authCallback({ uid: 'uid-nobody' });
    expect(await p1).toBeNull();

    const p2 = isSiteAdmin({}, fakeApp);
    authCallback({ uid: 'uid-nobody' });
    expect(await p2).toBe(false);

    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    const p3 = isSiteAdmin({}, fakeApp);
    authCallback({ uid: ADMIN_UID });
    expect(await p3).toBe(true);
  });

  it('a non-admin role value is not admin (future roles stay non-privileged by default)', async () => {
    mockStore['site_roles/uid-mod'] = { role: 'moderator' };
    const p = isSiteAdmin({}, fakeApp);
    authCallback({ uid: 'uid-mod' });
    expect(await p).toBe(false);
  });

  it('isSiteModerator answers true only for role moderator (three-tier model)', async () => {
    mockStore['site_roles/uid-mod'] = { role: 'moderator' };
    const p1 = isSiteModerator({}, fakeApp);
    authCallback({ uid: 'uid-mod' });
    expect(await p1).toBe(true);

    // Admin is NOT the moderator role — the tiers are distinct answers;
    // callers that want "either" ask getSiteRole and check both.
    mockStore[`site_roles/${ADMIN_UID}`] = { role: 'admin' };
    const p2 = isSiteModerator({}, fakeApp);
    authCallback({ uid: ADMIN_UID });
    expect(await p2).toBe(false);

    const p3 = isSiteModerator({}, fakeApp);
    authCallback({ uid: 'uid-nobody' });
    expect(await p3).toBe(false);

    const p4 = isSiteModerator({}, fakeApp);
    authCallback(null); // legacy/signed-out — no verifiable identity
    expect(await p4).toBe(false);
  });

  it('getSiteRole never throws when the read fails — the gate just stays closed', async () => {
    // No live user at all (auth publishes null) + no doc: both paths null.
    const p = getSiteRole({}, fakeApp);
    authCallback(null);
    expect(await p).toBeNull();
  });
});

describe('Retired passphrase surface', () => {
  it('register/login/adminResetPassword/validatePassphrase are gone from the module', async () => {
    const mod = await import('../identity.js');
    expect(mod.register).toBeUndefined();
    expect(mod.login).toBeUndefined();
    expect(mod.adminResetPassword).toBeUndefined();
    expect(mod.setNewPassphrase).toBeUndefined();
    expect(mod.validatePassphrase).toBeUndefined();
    expect(mod.hashPassphrase).toBeUndefined();
  });
});

// ==================== Phase 2: site access from the worker (/api/me) ====================
//
// The UI's role answer now comes from the audiobook worker's GET /api/me —
// server-verified token, estate-checked, capability list per §6 — with the
// PRE-Phase-2 behaviour (owner break-glass + site_roles own-doc read) kept
// as the fallback when the worker cannot answer. These tests pin the four
// distinct outcomes: worker answer wins; a definitive 401/403 fails CLOSED;
// an outage (5xx / unreachable) falls back to site_roles so the owner is
// never locked out of admin.html by a worker incident; break-glass never
// even asks the network.
//
// ⚠️ The existing "Admin gate" describe above runs with users that have no
// getIdToken and no fetch stub — those tests now exercise the fallback path
// end to end, unchanged. That is deliberate double duty: the old contract
// IS the fallback contract.

describe('Site access — /api/me is the source, site_roles the fallback', () => {
  const ADMIN_UID = 'tX912OtdBheUhIe4kLDsGuJwE3D2';
  const OWNER_EMAIL = 'nbaslamking@gmail.com';

  function meUser(uid, email = 'someone@example.com', token = 'live-id-token') {
    return { uid, email, getIdToken: vi.fn(async () => token) };
  }

  function stubMeFetch(answer, status = 200) {
    const mock = vi.fn(async () => ({ ok: status >= 200 && status < 300, status, json: async () => answer }));
    vi.stubGlobal('fetch', mock);
    return mock;
  }

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('sends the live ID token to /api/me and answers with the worker role + capabilities', async () => {
    const fetchMock = stubMeFetch({
      signedIn: true, email: 'mod@example.com', role: 'moderator',
      capabilities: ['read', 'rate', 'download', 'upload', 'operateClub', 'manageUsers'],
      estate: { mode: 'shadow', status: 'approved', stale: false },
    });
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser('uid-mod', 'mod@example.com'));
    const access = await p;

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toBe(SITE_ME_URL);
    expect(url).toBe('https://audiobook-api.heygabi.ai/api/me');
    expect(opts.headers.Authorization).toBe('Bearer live-id-token');
    expect(access.source).toBe('worker');
    expect(access.role).toBe('moderator');
    expect(access.capabilities).toContain('operateClub');
    // and the admin gate reads the SAME answer: a moderator is not an admin
    expect(await resolveAdmin({}, fakeApp)).toBe(false);
  });

  it('an /api/me admin answer opens the admin gate with NO site_roles doc — the worker is the source', async () => {
    stubMeFetch({
      signedIn: true, email: 'admin@example.com', role: 'admin',
      capabilities: ['read', 'rate', 'download', 'upload', 'operateClub', 'manageClub', 'administerClub', 'removeAnyReview', 'manageUsers'],
      estate: { mode: 'shadow', status: 'approved', stale: false },
    });
    expect(mockStore['site_roles/uid-worker-admin']).toBeUndefined();
    const p = resolveAdmin({}, fakeApp);
    authCallback(meUser('uid-worker-admin', 'admin@example.com'));
    expect(await p).toBe(true);
    expect(isAdmin()).toBe(true);
  });

  it('a definitive 401 fails CLOSED — even a standing site_roles admin doc does not resurrect the gate', async () => {
    // The worker could not verify the token; "we could not tell" must never
    // render as a role, and this is a refusal, not an outage.
    mockStore['site_roles/uid-401'] = { role: 'admin' };
    stubMeFetch({ error: 'unauthenticated' }, 401);
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser('uid-401'));
    const access = await p;
    expect(access.role).toBe('guest');
    expect(access.capabilities).toEqual([]);
    expect(access.source).toBe('worker');
    expect(await resolveAdmin({}, fakeApp)).toBe(false);
  });

  it('an OUTAGE (502) falls back to the site_roles read — a worker incident cannot lock the admin out', async () => {
    mockStore['site_roles/uid-502'] = { role: 'admin' };
    stubMeFetch({ error: 'firestore_error' }, 502);
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser('uid-502'));
    const access = await p;
    expect(access.source).toBe('fallback');
    expect(access.role).toBe('admin');
    expect(access.capabilities).toContain('removeAnyReview');
    expect(await resolveAdmin({}, fakeApp)).toBe(true);
  });

  it('an unreachable worker (fetch rejects) falls back the same way, and a moderator maps to operateClub', async () => {
    mockStore['site_roles/uid-off'] = { role: 'moderator' };
    const failing = vi.fn(async () => { throw new TypeError('Failed to fetch'); });
    vi.stubGlobal('fetch', failing);
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser('uid-off'));
    const access = await p;
    expect(access.source).toBe('fallback');
    expect(access.role).toBe('moderator');
    // openDrive joined the moderator fallback 2026-12-25 (owner: Drive links moderator+ only).
    expect(access.capabilities).toEqual(['operateClub', 'openDrive']);
    expect(await resolveAdmin({}, fakeApp)).toBe(false); // moderator is not admin
  });

  it('the owner break-glass answers from the LIVE token email and never asks the network', async () => {
    const fetchMock = stubMeFetch({ role: 'guest', capabilities: [] });
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser(ADMIN_UID, OWNER_EMAIL));
    const access = await p;
    expect(access.source).toBe('break-glass');
    expect(access.role).toBe('admin');
    expect(fetchMock).not.toHaveBeenCalled();
    expect(await resolveAdmin({}, fakeApp)).toBe(true);
  });

  it('the Shelf button follows the Shelf DOOR: approved + audiobook grant + member role', () => {
    // Owner 2026-12-25: "Same as Shelf login", then "Keep guests off" — mirrors auth-worker decideShelf + SHELF_ROLE_FLOOR.
    const ok = { status: 'approved', visibility: ['audiobook', 'library'] };
    expect(shelfDoorAllows(ok, 'member')).toBe(true);
    expect(shelfDoorAllows(ok, 'admin')).toBe(true);
    expect(shelfDoorAllows(ok, 'guest')).toBe(false);
    expect(shelfDoorAllows(ok, null)).toBe(false);
    expect(shelfDoorAllows({ status: 'approved', visibility: ['library'] }, 'member')).toBe(false);
    expect(shelfDoorAllows({ status: 'pending', visibility: ['audiobook'] }, 'member')).toBe(false);
    expect(shelfDoorAllows({ status: 'revoked', visibility: [] }, 'owner')).toBe(false);
    expect(shelfDoorAllows(null, 'owner')).toBe(false);
  });

  it('VIEW AS offers your own rung and every one below it, nothing above', () => {
    // Owner 2026-12-25: "Make the view as drop down work for any roles yours and lower".
    expect(viewAsOptions({ role: 'admin', capabilities: [], source: 'break-glass' }))
      .toEqual({ realRole: 'owner', below: ['admin', 'moderator', 'contributor', 'member', 'guest'] });
    expect(viewAsOptions({ role: 'moderator', capabilities: [], source: 'worker' }))
      .toEqual({ realRole: 'moderator', below: ['contributor', 'member', 'guest'] });
    // While mimicking, the list still comes from the REAL rung.
    expect(viewAsOptions({ role: 'member', capabilities: [], source: 'view-as', realRole: 'moderator' }).below)
      .toEqual(['contributor', 'member', 'guest']);
    expect(viewAsOptions({ role: 'member', capabilities: [], source: 'worker' }).below).toEqual(['guest']);
    expect(viewAsOptions({ role: 'guest', capabilities: [], source: 'worker' }).below).toEqual([]);
    expect(viewAsOptions(null).below).toEqual([]);
  });

  it('VIEW AS is ignored off the dev lane — a stored ab_view_as changes nothing on prod', async () => {
    // Owner 2026-12-25 role mimic: dev-only. The test page is not /dev/, so the
    // break-glass still answers and /api/me is never asked with ?view_as=.
    globalThis.localStorage?.setItem?.('ab_view_as', 'member');
    const fetchMock = stubMeFetch({ role: 'member', capabilities: ['read'] });
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser(ADMIN_UID, OWNER_EMAIL));
    const access = await p;
    expect(access.source).toBe('break-glass');
    expect(access.capabilities).toContain('openDrive');
    expect(fetchMock).not.toHaveBeenCalled();
    globalThis.localStorage?.removeItem?.('ab_view_as');
  });

  it('no live session answers null — nothing verifiable to ask about', async () => {
    const fetchMock = stubMeFetch({});
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(null);
    expect(await p).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('caches one answer per page load, and logout() forgets it', async () => {
    const fetchMock = stubMeFetch({
      signedIn: true, email: 'mod@example.com', role: 'moderator',
      capabilities: ['operateClub'], estate: { mode: 'off', status: null, stale: false },
    });
    const p1 = resolveSiteAccess({}, fakeApp);
    const p2 = resolveSiteAccess({}, fakeApp);
    expect(p2).toBe(p1); // same in-flight promise
    authCallback(meUser('uid-cache', 'mod@example.com'));
    await p1;
    expect(fetchMock).toHaveBeenCalledTimes(1);

    logout(); // WHO changed — the cached access must not survive
    const p3 = resolveSiteAccess({}, fakeApp);
    expect(p3).not.toBe(p1);
    authCallback(meUser('uid-cache', 'mod@example.com'));
    await p3;
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('a 200 with a malformed body is treated as an outage, not an answer', async () => {
    mockStore['site_roles/uid-weird'] = { role: 'admin' };
    stubMeFetch({ nothing: 'useful' }, 200);
    const p = resolveSiteAccess({}, fakeApp);
    authCallback(meUser('uid-weird'));
    const access = await p;
    expect(access.source).toBe('fallback');
    expect(access.role).toBe('admin');
  });
});

// ==========================================================================
// ESTATE SSO — adoption on audiobooks. + ebooks. (sso-design.md §8c.5)
//
// The owner's complaint, verbatim: "Ebooks makes me login every time why is it
// not inheriting login from main page?" Firebase auth state is per-ORIGIN, so
// a sign-in on the apex left this site signed out. The fix is a parent-domain
// HttpOnly cookie traded for a Worker-minted custom token.
//
// ⚠️ WHAT THESE TESTS ARE FOR, and what they cannot be. The signed-in hop
// itself needs two real origins, a real cookie and a real Google session —
// that is the owner's attended test, scripted in docs/access/ESTATE_SSO.md.
// What is mechanical, and therefore pinned here, is the part that would fail
// SILENTLY: credentials:'include' in BOTH directions (without it the browser
// drops the Set-Cookie while every status still reads 200), the legacy guard
// that must never yank a v1 name out from under somebody, and the rule that
// every failure path leaves the page exactly as it is today.
// ==========================================================================

describe('Estate SSO — publishing this origin sign-in', () => {
  const SESSION_URL = 'https://auth.heygabi.ai/api/session';

  function ssoUser(uid, token = 'live-id-token') {
    return { uid, getIdToken: async () => token };
  }
  function stubFetch(ok = true, answer = {}) {
    const mock = vi.fn(async () => ({ ok, json: async () => answer }));
    vi.stubGlobal('fetch', mock);
    return mock;
  }

  afterEach(() => { vi.unstubAllGlobals(); });

  it('POSTs the bearer to /api/session WITH credentials — the whole mechanism', async () => {
    const fetchMock = stubFetch();
    expect(await publishEstateSession(fakeApp, ssoUser('uid-pub'))).toBe(true);
    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toBe(SESSION_URL);
    expect(opts.method).toBe('POST');
    expect(opts.headers.Authorization).toBe('Bearer live-id-token');
    // ⚠️ The silent killer: without this the Set-Cookie is dropped on the way
    // back and the mechanism no-ops while every status code reads 200.
    expect(opts.credentials).toBe('include');
  });

  it('publishes once per browser session per uid — a D1 row per navigation is what that avoids', async () => {
    const fetchMock = stubFetch();
    expect(await publishEstateSession(fakeApp, ssoUser('uid-once'))).toBe(true);
    expect(await publishEstateSession(fakeApp, ssoUser('uid-once'))).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // A DIFFERENT account is a different session, and does publish.
    expect(await publishEstateSession(fakeApp, ssoUser('uid-other'))).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('a REFUSED publish is not marked — the next page load retries rather than silently never', async () => {
    const failing = stubFetch(false);
    expect(await publishEstateSession(fakeApp, ssoUser('uid-retry'))).toBe(false);
    vi.unstubAllGlobals();
    const ok = stubFetch(true);
    expect(await publishEstateSession(fakeApp, ssoUser('uid-retry'))).toBe(true);
    expect(failing).toHaveBeenCalledTimes(1);
    expect(ok).toHaveBeenCalledTimes(1);
  });

  it('a thrown fetch answers false rather than propagating — the estate just does not learn', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('network down'); }));
    await expect(publishEstateSession(fakeApp, ssoUser('uid-offline'))).resolves.toBe(false);
  });

  it('never asks with no live session — a legacy or stub mirror has no token to send', async () => {
    const fetchMock = stubFetch();
    const p = publishEstateSession(fakeApp);
    authCallback(null);
    expect(await p).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('logout() drops the publish marks, so a later sign-in re-publishes', async () => {
    const fetchMock = stubFetch();
    await publishEstateSession(fakeApp, ssoUser('uid-back'));
    logout();
    await publishEstateSession(fakeApp, ssoUser('uid-back'));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe('Estate SSO — inheriting a sign-in from another surface', () => {
  const TOKEN_URL = 'https://auth.heygabi.ai/api/session/token';

  afterEach(() => { vi.unstubAllGlobals(); signInWithCustomTokenMock.mockClear(); });

  it('trades the cookie for a custom token and signs in locally', async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, json: async () => ({ token: 'minted' }) }));
    vi.stubGlobal('fetch', fetchMock);

    expect(await inheritEstateSession(fakeApp)).toBe(true);
    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toBe(TOKEN_URL);
    expect(opts.method).toBe('POST');
    // ⚠️ The same silent killer in the other direction: without credentials
    // the cookie is never SENT, and the Worker answers 401 to a signed-in
    // person while the page reports nothing at all.
    expect(opts.credentials).toBe('include');
    expect(signInWithCustomTokenMock).toHaveBeenCalledTimes(1);
    expect(signInWithCustomTokenMock.mock.calls[0][1]).toBe('minted');
  });

  it('EVERY refusal degrades to exactly today signed-out page', async () => {
    // 401 no_session (no cookie — the ordinary case), 403 estate_revoked,
    // 503 token_signer_unset. A visitor can do nothing about any of them, so
    // none is ever surfaced; the page simply says "Sign in", as it does today.
    for (const status of [401, 403, 503, 500]) {
      vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status, json: async () => ({}) })));
      expect(await inheritEstateSession(fakeApp)).toBe(false);
      vi.unstubAllGlobals();
    }
    expect(signInWithCustomTokenMock).not.toHaveBeenCalled();
  });

  it('a 200 with no token, a thrown fetch, and a rejected exchange all answer false', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({}) })));
    expect(await inheritEstateSession(fakeApp)).toBe(false);
    vi.unstubAllGlobals();

    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    expect(await inheritEstateSession(fakeApp)).toBe(false);
    vi.unstubAllGlobals();

    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ token: 'bad' }) })));
    signInWithCustomTokenMock.mockRejectedValueOnce(new Error('auth/invalid-custom-token'));
    expect(await inheritEstateSession(fakeApp)).toBe(false);
  });
});

describe('Estate SSO — the decision and the legacy guard (owner decision Q5)', () => {
  // ⚠️ startEstateSso takes the user the auth mirror's listener was just
  // handed, rather than opening its own onAuthStateChanged. That is a
  // deliberate design choice (one subscription, and the answer is only
  // knowable at that moment), and it is what makes these cases plain calls
  // with no listener juggling.
  const liveFbUser = (uid = 'uid-local') => ({ uid, getIdToken: async () => 'tok' });

  afterEach(() => { vi.unstubAllGlobals(); signInWithCustomTokenMock.mockClear(); });

  it('signed in HERE already → publishes, and inherits nothing', async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, json: async () => ({}) }));
    vi.stubGlobal('fetch', fetchMock);

    expect(await startEstateSso(fakeApp, liveFbUser())).toBe(false);
    expect(fetchMock.mock.calls[0][0]).toBe('https://auth.heygabi.ai/api/session');
    expect(signInWithCustomTokenMock).not.toHaveBeenCalled();
  });

  it('signed out here, cookie present → inherits silently', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ token: 'minted' }) })));
    expect(await startEstateSso(fakeApp, null)).toBe(true);
    expect(signInWithCustomTokenMock).toHaveBeenCalledTimes(1);
  });

  it('signed out here, NO cookie → stays signed out, exactly as today', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 401, json: async () => ({ error: 'no_session' }) })));
    expect(await startEstateSso(fakeApp, null)).toBe(false);
    expect(getSession()).toBeNull();
    expect(signInWithCustomTokenMock).not.toHaveBeenCalled();
  });

  it('NEVER inherits over a LEGACY v1 mirror — the upgrade button stays the one door', async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, json: async () => ({ token: 'minted' }) }));
    vi.stubGlobal('fetch', fetchMock);
    setLegacyMirror('Divaelf'); // a name captured before 2026-08-14, no marker

    expect(await startEstateSso(fakeApp, null)).toBe(false);
    // Not even asked: a silent sign-in would replace the name their reviews
    // are filed under, and say nothing about it.
    expect(fetchMock).not.toHaveBeenCalled();
    expect(signInWithCustomTokenMock).not.toHaveBeenCalled();
    expect(getSession().displayName).toBe('Divaelf');
    expect(getSession().legacy).toBe(true);
  });

  it('never inherits over the dev-lane STUB either — it is a test fixture, not a person', async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, json: async () => ({ token: 'minted' }) }));
    vi.stubGlobal('fetch', fetchMock);
    setLiveMirror('Automation');
    localStorage.setItem('ab_identity_live', 'stub');

    expect(await startEstateSso(fakeApp, null)).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('a live-marked mirror with no session behind it is NOT protected — that is residue', async () => {
    // Marker '1' means the auth listener wrote it. If Firebase now says "no
    // user", the row is stale residue, not a legacy identity, and inheriting
    // is the right answer.
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ token: 'minted' }) })));
    setLiveMirror('Skylar');
    expect(await startEstateSso(fakeApp, null)).toBe(true);
  });

  it('no app → false, and nothing is asked', async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, json: async () => ({}) }));
    vi.stubGlobal('fetch', fetchMock);
    expect(await startEstateSso(undefined, null)).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('a thrown publish or exchange never escapes — the page is never broken by SSO', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('network down'); }));
    await expect(startEstateSso(fakeApp, liveFbUser('uid-boom'))).resolves.toBe(false);
    await expect(startEstateSso(fakeApp, null)).resolves.toBe(false);
  });
});

describe('Estate SSO — sign-out clears the cookie so the sign-in stops travelling', () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it('signOutGoogle DELETEs /api/session with credentials', async () => {
    const fetchMock = vi.fn(async () => ({ ok: true, json: async () => ({}) }));
    vi.stubGlobal('fetch', fetchMock);

    await signOutGoogle(fakeApp);

    expect(signOutSpy).toHaveBeenCalled();
    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toBe('https://auth.heygabi.ai/api/session');
    expect(opts.method).toBe('DELETE');
    expect(opts.credentials).toBe('include');
    expect(getSession()).toBeNull();
  });

  it('a failed cookie-clear never breaks the local sign-out', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    setLiveMirror('Skylar');
    await expect(signOutGoogle(fakeApp)).resolves.toBeUndefined();
    expect(getSession()).toBeNull();
  });
});
