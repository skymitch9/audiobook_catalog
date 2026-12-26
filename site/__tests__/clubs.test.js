// @vitest-environment jsdom
// Feature: book-clubs-phase1 — club create/browse/join/leave + members
import { describe, it, expect, beforeEach, vi } from 'vitest';

// The Phase 1 shadow reporter (gate-shadow.js) fires fire-and-forget from
// the gated write paths under test; mock it so no test ever touches the
// network. Its own contract is pinned in gate-shadow.test.js.
vi.mock('../gate-shadow.js', () => ({ reportGate: vi.fn() }));

// --- In-memory Firestore mock ---
let mockStore = {};
const deletedPaths = []; // every delete the module issues, batched or not

vi.mock('firebase/firestore', () => {
  let autoId = 0;

  function makeSnap(path) {
    const d = mockStore[path];
    return { exists: () => !!d, data: () => d, id: path.split('/').pop() };
  }

  return {
    collection: (db, ...segs) => ({ _type: 'col', _path: segs.join('/') }),
    doc: (dbOrCol, ...segs) => {
      if (dbOrCol && dbOrCol._type === 'col') {
        autoId += 1;
        return { _path: `${dbOrCol._path}/auto${autoId}`, id: `auto${autoId}` };
      }
      return { _path: segs.join('/'), id: segs[segs.length - 1] };
    },
    getDoc: async (ref) => makeSnap(ref._path),
    setDoc: async (ref, data) => { mockStore[ref._path] = { ...data }; },
    updateDoc: async (ref, data) => { mockStore[ref._path] = { ...(mockStore[ref._path] || {}), ...data }; },
    deleteDoc: async (ref) => { deletedPaths.push(ref._path); delete mockStore[ref._path]; },
    query: (colRef, ...filters) => ({ _path: colRef._path, _filters: filters }),
    where: (field, op, value) => ({ field, op, value }),
    getDocs: async (q) => {
      const prefix = q._path + '/';
      const filters = q._filters || [];
      const docs = Object.entries(mockStore)
        .filter(([p]) => p.startsWith(prefix) && !p.slice(prefix.length).includes('/'))
        .map(([p, data]) => ({ id: p.split('/').pop(), data: () => data, exists: () => true }))
        .filter((d) =>
          filters.every((f) => {
            const v = d.data()[f.field];
            if (f.op === '==') return v === f.value;
            if (f.op === 'array-contains') return Array.isArray(v) && v.includes(f.value);
            return true;
          })
        );
      return { docs };
    },
    serverTimestamp: () => 'server-ts',
    runTransaction: async (db, fn) =>
      fn({
        get: async (ref) => makeSnap(ref._path),
        set: (ref, data) => { mockStore[ref._path] = { ...data }; },
        update: (ref, data) => { mockStore[ref._path] = { ...mockStore[ref._path], ...data }; },
        delete: (ref) => { deletedPaths.push(ref._path); delete mockStore[ref._path]; },
      }),
  };
});

// firebase/auth is pulled in transitively via identity.js; not exercised here.
vi.mock('firebase/auth', () => ({
  getAuth: vi.fn(),
  signInWithPopup: vi.fn(),
  GoogleAuthProvider: vi.fn(),
  onAuthStateChanged: vi.fn(),
  signOut: vi.fn(),
}));

const {
  validateClubName, validateClubDescription,
  createClub, getAllClubs, getMyClubs, getClub, getMembers,
  joinClub, leaveClub, removeMemberBySlug,
  setMemberRole, archiveClub, updateClubDetails,
  requestToJoin, getRequests, acceptRequest, rejectRequest,
  inviteMember, acceptInvite, declineInvite,
} = await import('../clubs.js');

const fakeDb = {};
const jane = { displayName: 'Jane Doe' };
const bob = { displayName: 'Bob Brown' };

async function makeClub(overrides = {}) {
  const result = await createClub(fakeDb, { name: 'LitRPG Legends', ...overrides }, jane);
  expect(result.success).toBe(true);
  return result.clubId;
}

beforeEach(() => {
  mockStore = {};
});

describe('validation', () => {
  it('rejects club names under 3 or over 40 chars', () => {
    expect(validateClubName('ab').valid).toBe(false);
    expect(validateClubName('  a  ').valid).toBe(false);
    expect(validateClubName('x'.repeat(41)).valid).toBe(false);
    expect(validateClubName('Sci-Fi Squad').valid).toBe(true);
  });

  it('rejects descriptions over 300 chars, allows empty', () => {
    expect(validateClubDescription('').valid).toBe(true);
    expect(validateClubDescription('x'.repeat(301)).valid).toBe(false);
  });
});

describe('createClub', () => {
  it('requires a session', async () => {
    const r = await createClub(fakeDb, { name: 'No Auth Club' }, null);
    expect(r.success).toBe(false);
  });

  it('creates the club with the creator as host and sole member', async () => {
    const clubId = await makeClub({ description: 'We read LitRPG.' });
    const club = await getClub(fakeDb, clubId);
    expect(club.name).toBe('LitRPG Legends');
    expect(club.hostSlug).toBe('jane doe');
    expect(club.memberCount).toBe(1);
    expect(club.memberSlugs).toEqual(['jane doe']);

    const members = await getMembers(fakeDb, clubId);
    expect(members).toHaveLength(1);
    expect(members[0].role).toBe('host');
    expect(members[0].displayName).toBe('Jane Doe');
  });

  it('rejects invalid names', async () => {
    const r = await createClub(fakeDb, { name: 'xy' }, jane);
    expect(r.success).toBe(false);
  });
});

describe('browse queries', () => {
  it('getAllClubs returns every club', async () => {
    await makeClub({ name: 'First Club' });
    await makeClub({ name: 'Second Club' });
    const all = await getAllClubs(fakeDb);
    expect(all.map((c) => c.name).sort()).toEqual(['First Club', 'Second Club']);
  });

  it('getMyClubs returns clubs containing the member', async () => {
    const clubId = await makeClub({ name: 'Janes Club' });
    await makeClub({ name: 'Also Janes' });
    await joinClub(fakeDb, clubId, bob);
    expect((await getMyClubs(fakeDb, 'Jane Doe')).length).toBe(2);
    expect((await getMyClubs(fakeDb, 'Bob Brown')).map((c) => c.name)).toEqual(['Janes Club']);
  });
});

describe('joinClub / leaveClub', () => {
  it('adds a member and keeps memberCount in sync', async () => {
    const clubId = await makeClub();
    const r = await joinClub(fakeDb, clubId, bob);
    expect(r.success).toBe(true);
    const club = await getClub(fakeDb, clubId);
    expect(club.memberCount).toBe(2);
    expect(club.memberSlugs).toContain('bob brown');
    const members = await getMembers(fakeDb, clubId);
    expect(members.find((m) => m.slug === 'bob brown').role).toBe('member');
  });

  it('is idempotent — rejoining changes nothing', async () => {
    const clubId = await makeClub();
    await joinClub(fakeDb, clubId, bob);
    await joinClub(fakeDb, clubId, bob);
    expect((await getClub(fakeDb, clubId)).memberCount).toBe(2);
    expect(await getMembers(fakeDb, clubId)).toHaveLength(2);
  });

  it('fails for a nonexistent club', async () => {
    const r = await joinClub(fakeDb, 'nope', bob);
    expect(r.success).toBe(false);
  });

  it('a member can leave; count and docs update', async () => {
    const clubId = await makeClub();
    await joinClub(fakeDb, clubId, bob);
    const r = await leaveClub(fakeDb, clubId, bob);
    expect(r.success).toBe(true);
    expect((await getClub(fakeDb, clubId)).memberCount).toBe(1);
    expect(await getMembers(fakeDb, clubId)).toHaveLength(1);
  });

  it('host leaving passes host to the next member alphabetically', async () => {
    const clubId = await makeClub(); // jane doe hosts
    await joinClub(fakeDb, clubId, bob); // bob brown
    const r = await leaveClub(fakeDb, clubId, jane);
    expect(r.success).toBe(true);
    expect(r.outcome).toBe('transferred');
    const club = await getClub(fakeDb, clubId);
    expect(club.hostSlug).toBe('bob brown');
    expect(club.hostDisplayName).toBe('Bob Brown');
    expect(club.memberCount).toBe(1);
    const members = await getMembers(fakeDb, clubId);
    expect(members.find(m => m.slug === 'bob brown').role).toBe('host');
    expect(members.find(m => m.slug === 'jane doe')).toBeUndefined();
  });

  it('last member leaving archives the club in place (recoverable)', async () => {
    const clubId = await makeClub();
    const r = await leaveClub(fakeDb, clubId, jane);
    expect(r.success).toBe(true);
    expect(r.outcome).toBe('archived');
    const club = await getClub(fakeDb, clubId);
    expect(club.archived).toBe(true);
    expect(club.memberCount).toBe(0);
    // hidden from lists but still in the db
    expect(await getAllClubs(fakeDb)).toHaveLength(0);
    expect(await getMyClubs(fakeDb, 'Jane Doe')).toHaveLength(0);
  });

  it('mods still cannot remove the host directly', async () => {
    const clubId = await makeClub();
    expect((await removeMemberBySlug(fakeDb, clubId, 'jane doe')).success).toBe(false);
  });
});

describe('setMemberRole', () => {
  it('promotes and demotes members', async () => {
    const clubId = await makeClub();
    await joinClub(fakeDb, clubId, bob);
    expect((await setMemberRole(fakeDb, clubId, 'bob brown', 'moderator')).success).toBe(true);
    expect((await getMembers(fakeDb, clubId)).find((m) => m.slug === 'bob brown').role).toBe('moderator');
    expect((await setMemberRole(fakeDb, clubId, 'bob brown', 'member')).success).toBe(true);
  });

  it("refuses to change the host's role or use invalid roles", async () => {
    const clubId = await makeClub();
    expect((await setMemberRole(fakeDb, clubId, 'jane doe', 'member')).success).toBe(false);
    expect((await setMemberRole(fakeDb, clubId, 'jane doe', 'admin')).success).toBe(false);
  });
});

describe('updateClubDetails', () => {
  it('updates name, description, emoji, and joinMode', async () => {
    const clubId = await makeClub();
    const r = await updateClubDetails(fakeDb, clubId, {
      name: 'Renamed Club', description: 'New blurb', emoji: '🎧', joinMode: 'application',
    });
    expect(r.success).toBe(true);
    const club = await getClub(fakeDb, clubId);
    expect(club.name).toBe('Renamed Club');
    expect(club.joinMode).toBe('application');
  });

  it('validates fields', async () => {
    const clubId = await makeClub();
    expect((await updateClubDetails(fakeDb, clubId, { name: 'xy' })).success).toBe(false);
    expect((await updateClubDetails(fakeDb, clubId, { joinMode: 'secret' })).success).toBe(false);
    expect((await getClub(fakeDb, clubId)).name).toBe('LitRPG Legends');
  });
});

describe('join requests (application mode)', () => {
  it('request -> accept makes an active member and clears the request', async () => {
    const clubId = await makeClub();
    await updateClubDetails(fakeDb, clubId, { joinMode: 'application' });
    expect((await requestToJoin(fakeDb, clubId, bob)).success).toBe(true);
    expect((await getRequests(fakeDb, clubId)).map(r => r.slug)).toEqual(['bob brown']);

    expect((await acceptRequest(fakeDb, clubId, 'bob brown')).success).toBe(true);
    expect(await getRequests(fakeDb, clubId)).toHaveLength(0);
    const club = await getClub(fakeDb, clubId);
    expect(club.memberSlugs).toContain('bob brown');
    expect(club.memberCount).toBe(2);
    expect((await getMembers(fakeDb, clubId)).find(m => m.slug === 'bob brown').status).toBe('active');
  });

  it('reject clears the request without adding a member', async () => {
    const clubId = await makeClub();
    await requestToJoin(fakeDb, clubId, bob);
    await rejectRequest(fakeDb, clubId, 'bob brown');
    expect(await getRequests(fakeDb, clubId)).toHaveLength(0);
    expect((await getClub(fakeDb, clubId)).memberCount).toBe(1);
  });
});

describe('invitations (manual add)', () => {
  it('invite pins the club in getMyClubs with invited flag, first in list', async () => {
    const clubId = await makeClub({ name: 'Inviting Club' });
    const otherId = await makeClub({ name: 'Other Club' });
    await joinClub(fakeDb, otherId, bob);

    expect((await inviteMember(fakeDb, clubId, 'Bob Brown')).success).toBe(true);
    const mine = await getMyClubs(fakeDb, 'Bob Brown');
    expect(mine[0].name).toBe('Inviting Club');
    expect(mine[0].invited).toBe(true);
    expect(mine[1].invited).toBe(false);
    expect((await getClub(fakeDb, clubId)).memberCount).toBe(1);
  });

  it('accept converts the invite to active membership', async () => {
    const clubId = await makeClub();
    await inviteMember(fakeDb, clubId, 'Bob Brown');
    expect((await acceptInvite(fakeDb, clubId, bob)).success).toBe(true);
    const club = await getClub(fakeDb, clubId);
    expect(club.invitedSlugs).toEqual([]);
    expect(club.memberSlugs).toContain('bob brown');
    expect(club.memberCount).toBe(2);
    expect((await getMembers(fakeDb, clubId)).find(m => m.slug === 'bob brown').status).toBe('active');
  });

  it('decline removes the invite entirely', async () => {
    const clubId = await makeClub();
    await inviteMember(fakeDb, clubId, 'Bob Brown');
    expect((await declineInvite(fakeDb, clubId, bob)).success).toBe(true);
    expect((await getClub(fakeDb, clubId)).invitedSlugs).toEqual([]);
    expect((await getMembers(fakeDb, clubId)).find(m => m.slug === 'bob brown')).toBeUndefined();
    expect(await getMyClubs(fakeDb, 'Bob Brown')).toHaveLength(0);
  });

  it('rejects duplicate invites and inviting existing members', async () => {
    const clubId = await makeClub();
    await inviteMember(fakeDb, clubId, 'Bob Brown');
    expect((await inviteMember(fakeDb, clubId, 'Bob Brown')).success).toBe(false);
    expect((await inviteMember(fakeDb, clubId, 'Jane Doe')).success).toBe(false);
  });
});

describe('archiveClub — the site never hard-deletes a club', () => {
  const host = { uid: null, role: 'host', siteRole: null };

  it('hides the club from every list and deletes nothing', async () => {
    const clubId = await makeClub();
    await joinClub(fakeDb, clubId, bob);
    const before = JSON.parse(JSON.stringify(mockStore));
    deletedPaths.length = 0;

    expect(await archiveClub(fakeDb, clubId, host)).toEqual({ success: true });

    expect(deletedPaths).toEqual([]);
    expect(await getAllClubs(fakeDb)).toEqual([]);
    expect(await getMyClubs(fakeDb, 'Bob Brown')).toEqual([]);
    // Every doc survives, and only the two archive fields were added.
    const clubPath = Object.keys(before).find((p) => p.endsWith(`/${clubId}`));
    expect(mockStore).toEqual({
      ...before,
      [clubPath]: { ...before[clubPath], archived: true, archivedAt: 'server-ts' },
    });
  });

  it('THE BUG: a display-name host off a claimed roster is refused with the club intact', async () => {
    const clubId = await makeClub();
    const clubPath = Object.keys(mockStore).find((p) => p.endsWith(`/${clubId}`));
    mockStore[clubPath].managerUids = { u1: { role: 'host', displayName: 'Rowan' } };
    const before = JSON.parse(JSON.stringify(mockStore));

    const r = await archiveClub(fakeDb, clubId, { uid: 'someone-else', role: 'host' });
    expect(r.success).toBe(false);
    expect(r.error).toBe("You can't archive this club. Ask Rowan or a site admin.");
    expect(mockStore).toEqual(before);

    expect((await archiveClub(fakeDb, clubId, { uid: 'u1' })).success).toBe(true);
  });

  it('refuses a plain member, a missing viewer and a missing club in words', async () => {
    const clubId = await makeClub();
    expect((await archiveClub(fakeDb, clubId, { role: 'member' })).error).toMatch(/Ask the host or a site admin/);
    expect((await archiveClub(fakeDb, clubId)).success).toBe(false);
    expect(await archiveClub(fakeDb, 'nope', host)).toEqual({ success: false, error: 'Club not found.' });
    expect((await getClub(fakeDb, clubId)).archived).toBeUndefined();
  });
});

// ==================== Phase 1 shadow reports (auth migration §4) ====================
//
// One report per gated user action, in the worker's ACTION_GATES vocabulary,
// fired AFTER the write path runs (success or failure). reportGate is mocked
// at the top of this file — proof by construction that the module only ever
// calls it fire-and-forget and no asserted outcome depends on it.

describe('Phase 1 shadow reports — clubs.js gated writes', () => {
  let reportGate;
  beforeEach(async () => {
    ({ reportGate } = await import('../gate-shadow.js'));
    reportGate.mockClear();
  });

  it('updateClubDetails reports club.updateStructural for a STRUCTURAL-tier change', async () => {
    const clubId = await makeClub();
    reportGate.mockClear(); // createClub is a member action — nothing gated
    const r = await updateClubDetails(fakeDb, clubId, { joinMode: 'application' });
    expect(r.success).toBe(true);
    expect(reportGate).toHaveBeenCalledTimes(1);
    expect(reportGate).toHaveBeenCalledWith('club.updateStructural', { clubId, succeeded: true });
  });

  it('a next-meeting change reports club.setNextMeeting; a save touching BOTH tiers reports both', async () => {
    const clubId = await makeClub();
    reportGate.mockClear();
    const r1 = await updateClubDetails(fakeDb, clubId, { nextMeetingAt: 1755400000000 });
    expect(r1.success).toBe(true);
    expect(reportGate.mock.calls).toEqual([['club.setNextMeeting', { clubId, succeeded: true }]]);

    reportGate.mockClear();
    const r2 = await updateClubDetails(fakeDb, clubId, {
      joinMode: 'open', nextMeetingAt: null, features: { polls: true },
    });
    expect(r2.success).toBe(true);
    // ⚠️ Both tiers ride ONE updateDoc, so both carry the same outcome — that
    // is the truth of the write, not a shortcut.
    expect(reportGate.mock.calls).toEqual([
      ['club.updateStructural', { clubId, succeeded: true }],
      ['club.setNextMeeting', { clubId, succeeded: true }],
    ]);
  });

  it('member-editable fields (name/description/emoji) report NOTHING — they stay browser-direct', async () => {
    const clubId = await makeClub();
    reportGate.mockClear();
    const r = await updateClubDetails(fakeDb, clubId, { name: 'New Name', emoji: '🚀' });
    expect(r.success).toBe(true);
    expect(reportGate).not.toHaveBeenCalled();
  });

  it('membership ops report their own actions', async () => {
    const clubId = await makeClub();
    await joinClub(fakeDb, clubId, bob);
    reportGate.mockClear();

    await setMemberRole(fakeDb, clubId, 'bob brown', 'moderator');
    expect(reportGate).toHaveBeenCalledWith('club.setMemberRole', { clubId, succeeded: true });

    await inviteMember(fakeDb, clubId, 'Carol');
    expect(reportGate).toHaveBeenCalledWith('club.inviteMember', { clubId, succeeded: true });

    await removeMemberBySlug(fakeDb, clubId, 'bob brown');
    expect(reportGate).toHaveBeenCalledWith('club.removeMember', { clubId, succeeded: true });
  });

  it('archiveClub reports club.delete — the Worker vocabulary for the same gate', async () => {
    const clubId = await makeClub();
    reportGate.mockClear();
    const r = await archiveClub(fakeDb, clubId, { role: 'host' });
    expect(r.success).toBe(true);
    expect(reportGate).toHaveBeenCalledTimes(1);
    expect(reportGate).toHaveBeenCalledWith('club.delete', { clubId, succeeded: true });
  });

  it('plain member actions — create/join/leave/requestToJoin — report nothing', async () => {
    const clubId = await makeClub();
    await joinClub(fakeDb, clubId, bob);
    await requestToJoin(fakeDb, clubId, { displayName: 'Carol C' });
    await leaveClub(fakeDb, clubId, bob);
    expect(reportGate).not.toHaveBeenCalled();
  });
});
