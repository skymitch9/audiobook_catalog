// clubs.js — book club system, Phase 1: create/browse/join/leave clubs + members
// ES module, browser-native (no build step)
// Design: docs/BOOK_CLUBS_DESIGN.md (gitignored; lives on the dev machine)

import {
  collection, doc, getDoc, getDocs, setDoc, deleteDoc, updateDoc,
  query, where, serverTimestamp, runTransaction, arrayUnion,
} from 'https://www.gstatic.com/firebasejs/10.8.0/firebase-firestore.js';
import { col } from './fb-env.js';
import { slugifyName } from './identity.js';
import { describeActionError } from './permission-ux.js';
import { reportGate } from './gate-shadow.js';
import { flagEnabled } from './flags.js';
import { seg, workerWrite } from './worker-writes.js';

/* ── Phase 3a: the Worker path, behind AUTH_ROUTES_CLUBS ──────────────────
 *
 * Nine of this file's write functions have a mirror route in the audiobook
 * Worker (catalog-platform/apps/audiobook-worker/src/enforce-routes.ts) — the
 * club doc PATCH, the two webhook routes, the manager claim, and the
 * four member/request ops. When `AUTH_ROUTES_CLUBS` is on, each calls its
 * route instead of writing Firestore; when it is off (the shipped default)
 * every one of them behaves exactly as it did before, and the browser-direct
 * code below is untouched.
 *
 * ⚠️ WHAT DOES **NOT** MOVE, and why each stays:
 *   createClub, joinClub, leaveClub, acceptInvite, declineInvite,
 *   requestToJoin, dismissRateNudge — MEMBER-OPEN surfaces (and archiveClub,
 *   which writes the same open fields as leaveClub). Design §1 keeps
 *   every member-open write browser-direct; there is no route to call and
 *   inventing one is out of scope.
 *   The member-editable half of updateClubDetails (name, description, emoji,
 *   avatarReadId, avatarCoverHref, promptsEnabled) — same reason, and the
 *   Worker actively REFUSES those keys (`"…" is not a worker-gated club
 *   field`), so they must be split off before the PATCH is sent.
 *
 * ⚠️ NO FALLBACK anywhere: a refused or unreachable Worker returns the worded
 * error and writes nothing (worker-writes.js rule 1).
 *
 * ⚠️ The `ab_gate_shadow` report fires on the DIRECT path only. On the Worker
 * path the Worker logs its own `ab_gate` line (mode `enforce`), and a shadow
 * line beside it would count one action twice in the soak ledger with a
 * `succeeded` bit describing an HTTP call rather than a Firestore write.
 */

/**
 * Validate a club name. 3-40 chars after trimming.
 * @returns {{ valid: boolean, error?: string }}
 */
export function validateClubName(name) {
  const trimmed = (name || '').trim();
  if (trimmed.length < 3) return { valid: false, error: 'Club name must be at least 3 characters.' };
  if (trimmed.length > 40) return { valid: false, error: 'Club name must be 40 characters or fewer.' };
  return { valid: true };
}

/**
 * Validate a club description. Optional, up to 300 chars.
 * @returns {{ valid: boolean, error?: string }}
 */
export function validateClubDescription(description) {
  if ((description || '').length > 300) {
    return { valid: false, error: 'Description must be 300 characters or fewer.' };
  }
  return { valid: true };
}

/**
 * Create a club. The creator becomes the host and first member.
 *
 * When the creator has a LIVE Firebase session, pass their auth uid as
 * `uid`: the club is then born CLAIMED — managerUids is stamped at create,
 * so rules enforce its manager writes from day one. Without a uid (legacy
 * session) the club is created unclaimed, exactly as before the uid layer.
 *
 * @param {object} db
 * @param {{name: string, description?: string, emoji?: string}} input
 * @param {{displayName: string}} session
 * @param {string|null} [uid] the creator's Firebase Auth uid, when live
 * @returns {Promise<{success: boolean, clubId?: string, error?: string}>}
 */
export async function createClub(db, input, session, uid = null) {
  if (!session || !session.displayName) {
    return { success: false, error: 'Sign in to create a club.' };
  }
  const nameCheck = validateClubName(input.name);
  if (!nameCheck.valid) return { success: false, error: nameCheck.error };
  const descCheck = validateClubDescription(input.description);
  if (!descCheck.valid) return { success: false, error: descCheck.error };

  const slug = slugifyName(session.displayName);
  const clubRef = doc(collection(db, col('clubs')));
  try {
    const clubDoc = {
      name: input.name.trim(),
      description: (input.description || '').trim(),
      emoji: input.emoji || '📚',
      avatarReadId: null,
      avatarCoverHref: '',
      joinMode: 'open',
      hostSlug: slug,
      hostDisplayName: session.displayName,
      memberSlugs: [slug],
      invitedSlugs: [],
      memberCount: 1,
      createdAt: serverTimestamp(),
    };
    if (uid) {
      clubDoc.managerUids = {
        [uid]: { role: 'host', displayName: session.displayName, claimedAt: Date.now() },
      };
    }
    await setDoc(clubRef, clubDoc);
    await setDoc(doc(db, col('clubs'), clubRef.id, 'members', slug), {
      displayName: session.displayName,
      role: 'host',
      status: 'active',
      joinedAt: serverTimestamp(),
    });
    return { success: true, clubId: clubRef.id };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/**
 * Fetch all clubs — every club is visible and joinable (small, trusted
 * user base; no private clubs or invite codes).
 */
export async function getAllClubs(db) {
  const snap = await getDocs(collection(db, col('clubs')));
  return snap.docs.map(d => ({ id: d.id, ...d.data() })).filter(c => !c.archived);
}

/**
 * Fetch clubs the user belongs to, plus clubs they've been invited to.
 * Invited clubs come first and carry `invited: true` so the UI can pin
 * them with accept/reject buttons.
 */
export async function getMyClubs(db, displayName) {
  const slug = slugifyName(displayName);
  const [invitedSnap, memberSnap] = await Promise.all([
    getDocs(query(collection(db, col('clubs')), where('invitedSlugs', 'array-contains', slug))),
    getDocs(query(collection(db, col('clubs')), where('memberSlugs', 'array-contains', slug))),
  ]);
  const seen = new Set();
  const out = [];
  for (const d of invitedSnap.docs) {
    seen.add(d.id);
    out.push({ id: d.id, ...d.data(), invited: true });
  }
  for (const d of memberSnap.docs) {
    if (!seen.has(d.id)) out.push({ id: d.id, ...d.data(), invited: false });
  }
  return out.filter(c => !c.archived);
}

// ==================== Club feature toggles ====================
//
// Every club feature added from 2026-08 on ships GATED behind a per-club
// toggle that club managers (host/moderator — enforced in the UI, like every
// manager action in this auth-free trust model) control from the Edit Club
// modal. The club doc carries a `features` map; each backlog feature adds ONE
// key here and one checkbox in club.html — no schema migration. A key absent
// from the club doc falls back to FEATURE_DEFAULTS.
//
// readingSchedule defaults OFF: every read has milestones by construction, so
// "on if the club uses milestones" would mean on for everyone. OFF means zero
// UI change for existing clubs until a manager opts in.
//
// ⚠️ SINCE 2026-08-18 THE CHECKBOXES LIVE IN **TWO** CONTAINERS in club.html —
// `#edit-features-field` (reading/discussion) and `#edit-discord-features-field`
// (the Discord-shaped keys) — after the owner's "it's getting pretty long"
// regrouping of the Edit Club modal into four <details> sections. Adding a key
// here still means adding ONE checkbox, but pick the right section AND add the
// read to the `input.features = {...}` object in club.html: updateClubDetails
// below REBUILDS this map from the key list, so a key nobody reads on save is a
// key DROPPED, not a key left alone. `site/__tests__/club-edit-sections.test.js`
// parses that object out of the page and fails if the two ever disagree.
export const FEATURE_DEFAULTS = {
  readingSchedule: false,   // due dates on sections + on-track/behind chips
  // Server-side pipeline (app/club_announcements.py) posts schedule changes,
  // due-date nudges and read start/finish to the club's own webhook. OFF by
  // default so no channel hears anything until a manager opts in.
  discordAnnouncements: false,
  // Poll-closed (and future poll-posted) embeds — backlog #2c. A SEPARATE
  // opt-in from discordAnnouncements above: a club can want meeting/due
  // nudges without poll chatter. OFF by default; the engine still checks
  // discordAnnouncements FIRST as the master gate (see
  // app/club_announcements.py feature_enabled/POLL_FEATURE_KEY) — this key
  // only matters once that master toggle is already on.
  discordPollAnnouncements: false,
  // Free-form, chapter-taggable polls (backlog #3). OFF by default like every
  // other opt-in feature; see the "Club polls" section of club-reads.js for
  // the data shape and spoiler-gating logic.
  polls: false,
  // Blind ratings reveal (backlog #4): members rate a read privately, a
  // manager reveals everyone's rating + the average together. OFF by
  // default; see the "Blind ratings" section of club-reads.js for the
  // browser-unreadable subcollection design and its trust-model trade-off.
  blindRatings: false,
  // Meeting scheduler RSVP + .ics download (backlog #5): members respond
  // Going/Maybe/Can't to the club's nextMeetingAt, and anyone can download a
  // client-generated calendar file for it. OFF by default; gates BOTH the
  // RSVP row and the .ics download button (single key covers the whole
  // feature — see the "Meeting RSVP" section of club-reads.js and
  // site/ics.js for the data shape and calendar-file builder).
  meetingRsvp: false,
  // Buddy-read pace graph (backlog #6): a per-member progress-over-time line
  // chart on the read page, plus the schedule's expected-pace line when one
  // is set. OFF by default. See the "Buddy-read pace graph" section of
  // club-reads.js for the append-only progress-history shape (no new
  // subcollection, no rules change) and the pure derivation/scaling helpers
  // club-read.html turns into hand-built SVG.
  paceGraph: false,
  // GABI's discussion questions, posted into the club's Discord channel
  // (2026-08-18). When a host presses "Post as GABI" on the read page, that
  // question — an ordinary comment with `isBot: true` — is also published to
  // the club's channel by the estate Discord bot, with a link back to where it
  // lives on the read page.
  //
  // OFF by default like every other opt-in, and doubly inert while off: the
  // Worker refuses any club that has not affirmatively set this, and a club
  // with no channel bound posts nowhere regardless. The channel is the one the
  // club's announcement webhook already points at (or an explicit
  // `discordChannelId` on `clubs/{id}/settings/discord`) — the SAME binding
  // the votable poll messages use, deliberately not a second one.
  //
  // ⚠️ A SEPARATE key from `discordAnnouncements`: that posts pipeline events
  // through the club's own webhook, this posts questions through the BOT,
  // which has to be in the club's server. A club can want either without the
  // other. ⚠️ Switching it on is QUIET — the Worker baselines a club the
  // first time it sees it and posts nothing that already existed, so only
  // questions posted from that moment on appear in the channel.
  discordQuestions: false,
};

/** Is a feature enabled for this club? Falls back to FEATURE_DEFAULTS. */
export function clubFeatureEnabled(club, key) {
  const map = club && club.features;
  if (map && typeof map === 'object' && key in map) return !!map[key];
  return !!FEATURE_DEFAULTS[key];
}

// ==================== Manager uid roster (enforced permissions) ====================
//
// Since 2026-08-14 the club doc may carry `managerUids`: a map of Firebase
// Auth uid -> { role: 'host'|'moderator', displayName, claimedAt }, recorded
// BESIDE the display-name roles (hostSlug, members/{slug}.role), which stay
// the presentation layer. firestore.rules enforces manager-only writes
// against this map — the FIRST rules clauses on this site that use
// request.auth. A club with no roster ("unclaimed") behaves exactly as
// before: that is the migration path for legacy clubs, not an oversight.
// Claiming is trust-on-first-use — while unclaimed, the first signed-in
// host/mod stamps their own uid — and the site admin (site_roles/{uid},
// see identity.js getSiteRole) is the repair path if the window is abused.

/**
 * Club-doc fields that rules gate behind the manager roster once a club is
 * claimed, SPLIT by tier. Three field-tiers as of 2026-08-16 (the site-ROLE
 * three-tier model — admin/moderator/club-mod — is a separate concept; see
 * the "Club manager enforcement" comment in firestore.rules):
 *   STRUCTURAL  — canManageClub (roster uid or site admin). The "club
 *     island": joinMode, features — a club mod runs these day to day.
 *   OPERATIONAL — canOperateClub (adds the site moderator).
 *   ADMINISTERED — canAdministerClub. The club's own settings:
 *     discordWebhookMask + the settings/discord subdoc holding the real URL.
 *   ROSTER      — canClaimManagerRole. managerUids itself.
 *
 * ⚠️ These last two were ONE tier ("RESTRICTED", site-admin-only) from
 * 2026-08-16 until 2026-08-17, when the owner approved splitting them. The
 * reasoning a future editor needs, because it is what changed:
 *   - the Discord webhook is an outbound CAPABILITY, and that is true — but
 *     it is ONE CLUB's capability, held by the people who already run that
 *     club's reading. Delegable to that club's bound managers, and since
 *     2026-08-17 it is delegated to exactly them (plus site moderator+, so
 *     the island never out-ranks the ladder).
 *   - managerUids is the roster the managers sit in; letting a manager
 *     rewrite it is peer-escalation (appointing other managers) — the class
 *     of move the estate ladder (docs/info/ROLES.md) outlaws with "grant
 *     only strictly beneath your own role". NOT delegable, ever. Its one
 *     open arm is the first claim on an unclaimed club, self-only.
 *   - keeping them together made the whole surface unusable and, worse,
 *     self-blocking: claiming is how one BECOMES a manager, so an admin
 *     floor on it meant nobody below admin could ever reach the island.
 * ⚠️ MUST match clubStructuralFieldsChanged() / clubOperationalFieldsChanged()
 * / clubWebhookFieldChanged() / clubManagerRosterChanged() in
 * firestore.rules — the test suite pins these lists as the contract.
 */
export const STRUCTURAL_CLUB_FIELDS = [
  'joinMode', 'features',
];

export const OPERATIONAL_CLUB_FIELDS = [
  'nextMeetingAt', 'nextMeetingNotes',
];

/**
 * ADMINISTERED — canAdministerClub. The club's own settings: the Discord
 * webhook's masked tail (and, off-doc, the settings/discord subdoc holding
 * the real URL). Since 2026-08-17 the club's OWN bound managers hold this,
 * as does a site moderator/admin.
 */
export const ADMINISTERED_CLUB_FIELDS = [
  'discordWebhookMask',
];

/**
 * ROSTER — canWriteManagerRoster. managerUids alone, on its own gate: a
 * signed-in person may claim an UNCLAIMED club for themselves, and after
 * that only a site moderator/admin may add anyone. Never a club manager —
 * appointing co-managers is peer-escalation.
 */
export const ROSTER_CLUB_FIELDS = [
  'managerUids',
];

/**
 * The two tiers above, together — what the single RESTRICTED tier covered
 * before the 2026-08-17 split. Kept as one name because "the fields no
 * ordinary member may touch" is still a useful set; the GATES differ, so
 * never gate on this list.
 */
export const RESTRICTED_CLUB_FIELDS = [
  ...ADMINISTERED_CLUB_FIELDS, ...ROSTER_CLUB_FIELDS,
];

/** The union — every manager-gated club-doc field, whichever tier. */
export const MANAGED_CLUB_FIELDS = [
  ...STRUCTURAL_CLUB_FIELDS, ...OPERATIONAL_CLUB_FIELDS, ...RESTRICTED_CLUB_FIELDS,
];

/**
 * The club-doc fields `PATCH /api/clubs/:clubId` accepts (Phase 3a) —
 * STRUCTURAL + OPERATIONAL, and nothing else.
 *
 * ⚠️ DERIVED, never retyped, so it cannot drift from the two tiers above that
 * firestore.rules is pinned against. The RESTRICTED tiers are deliberately
 * absent: the webhook and the manager roster have their own routes, and the
 * PATCH refuses them by name with a sentence naming the right endpoint.
 *
 * ⚠️ Everything NOT in this list — name, description, emoji, avatarReadId,
 * avatarCoverHref, promptsEnabled — is member-editable and stays
 * browser-direct (design §1). `updateClubDetails` therefore SPLITS an edit
 * that touches both, rather than sending the lot and being refused.
 */
export const WORKER_PATCHABLE_CLUB_FIELDS = [
  ...STRUCTURAL_CLUB_FIELDS, ...OPERATIONAL_CLUB_FIELDS,
];

/**
 * Read-doc fields rules gate the same way, split by tier — THREE tiers since
 * the 2026-08-17 MANAGECLUB SPLIT (owner decision, option B):
 *   LIFECYCLE   — finish/abandon (status, finishedAt) and the blind-ratings
 *     reveal flip (ratingsRevealed, revealedAt): canOperateClub — the club's
 *     own managers, or a site moderator.
 *   STRUCTURAL  — the slot ASSIGNMENT: canManageClub only.
 *   OPERATIONAL — the reading schedule: canOperateClub (site moderator too).
 *
 * ⚠️ WHY LIFECYCLE SPLIT OUT. The owner's line is "running the reading" vs
 * "destroying the thing". Finishing a read, removing one and revealing its
 * ratings are what whoever runs a club does week to week, so they sit with the
 * schedule and the polls; DELETING THE CLUB and editing its structure
 * (joinMode, features) are irreversible and did NOT move. The change a person
 * sees is the site MODERATOR arm — a club's own bound managers already passed
 * canManageClub on their own club.
 *
 * ⚠️ `slot` stays behind in STRUCTURAL on purpose. Measured 2026-08-17 against
 * club-reads.js: no client ever UPDATES it — startRead stamps it at create
 * (open, a member action) and finish/remove edit the club's activeSlots array
 * instead. The tier guards re-slotting an existing read, which nothing does.
 *
 * ⚠️ MUST match readLifecycleFieldsChanged() / readStructuralFieldsChanged() /
 * readOperationalFieldsChanged() in firestore.rules.
 */
export const LIFECYCLE_READ_FIELDS = [
  'status', 'finishedAt', 'ratingsRevealed', 'revealedAt',
];

export const STRUCTURAL_READ_FIELDS = [
  'slot',
];

export const OPERATIONAL_READ_FIELDS = [
  'milestones', 'scheduleUpdatedAt',
];

/** The union — every manager-gated read-doc field, whichever tier. */
export const MANAGED_READ_FIELDS = [
  ...LIFECYCLE_READ_FIELDS, ...STRUCTURAL_READ_FIELDS, ...OPERATIONAL_READ_FIELDS,
];

/** Does this club have a non-empty manager-uid roster? */
export function isClubClaimed(club) {
  const m = club && club.managerUids;
  return !!(m && typeof m === 'object' && Object.keys(m).length > 0);
}

/** Is this uid in the club's manager roster? */
export function isManagerUid(club, uid) {
  const m = club && club.managerUids;
  return !!(uid && m && typeof m === 'object'
            && Object.prototype.hasOwnProperty.call(m, uid));
}

/**
 * Mirror of the firestore.rules STRUCTURAL gate: may this uid perform
 * manager-gated writes on this club? Unclaimed clubs are open (migration
 * path); site admin is the break-glass.
 */
export function canManageClub(club, uid, siteAdmin = false) {
  return !isClubClaimed(club) || !!siteAdmin || isManagerUid(club, uid);
}

/**
 * Mirror of the firestore.rules OPERATIONAL gate (three-tier model):
 * everything canManageClub admits, plus the site MODERATOR — reading
 * schedule, polls management, next-meeting fields, membership ops and
 * content deletes, across every club. `siteRole` is the site_roles doc's
 * role string ('admin' | 'moderator') or null.
 */
export function canOperateClub(club, uid, siteRole = null) {
  return canManageClub(club, uid, siteRole === 'admin') || siteRole === 'moderator';
}

/**
 * Mirror of the firestore.rules ADMINISTERED gate — the club's own settings
 * (ADMINISTERED_CLUB_FIELDS: the Discord webhook).
 *
 * ⚠️ WIDENED 2026-08-17 (owner-approved, the CLUB MANAGER package): the
 * club's OWN bound managers hold this again. The 2026-08-16 tightening had
 * made it site-admin-only on the reasoning that a webhook is an outbound
 * capability — true, but it is ONE CLUB's outbound capability, held by the
 * people already running that club's reading, and lumping it in with the
 * manager roster made the whole surface unusable (the roster is the part
 * that must never be delegated; it moved to canWriteManagerRoster).
 *
 * `siteRole` is the site_roles doc's role string ('admin' | 'moderator') or
 * null — moderator counts, so the club island never out-ranks the ladder.
 * Unclaimed clubs stay open (transition safety, as with canManageClub).
 */
export function canAdministerClub(club, uid = null, siteRole = null) {
  return !isClubClaimed(club)
         || isManagerUid(club, uid)
         || siteRole === 'admin' || siteRole === 'moderator';
}

/**
 * Mirror of the firestore.rules ROSTER gate (canWriteManagerRoster): who may
 * write managerUids at all.
 *
 *   - an UNCLAIMED club is first-come-first-served to anyone signed in, and
 *     they may only ever add THEMSELVES (rules pin that with
 *     `keys().hasOnly([request.auth.uid])`; the UI never offers otherwise);
 *   - a CLAIMED club takes a site moderator or admin — never its own
 *     managers, because appointing co-managers is peer-escalation.
 *
 * Deliberately does NOT consult isManagerUid: managership is not an input
 * here, and adding it would be the escalation this gate exists to refuse.
 */
export function canClaimManagerRole(club, uid, siteRole = null) {
  if (!uid) return false;
  if (!isClubClaimed(club)) return true;
  return siteRole === 'admin' || siteRole === 'moderator';
}

/**
 * What this viewer may do in this club — the ONE answer every club button
 * asks (club.html and club-read.html), so a control is drawn exactly when
 * firestore.rules would accept the write behind it.
 *
 * A CLAIMED club is answered by the rules mirrors above: the roster uid and
 * the site role, never the display-name role. On an UNCLAIMED club rules are
 * open to everyone, so the display-name role is the only thing keeping the
 * controls off a passer-by's screen, exactly as before the uid layer.
 *
 *   archive, joinMode  canManageClub     (unclaimed: display host, site admin)
 *   features           canManageClub     (unclaimed: display host/mod, site admin)
 *   operate            canOperateClub    (unclaimed: display host/mod, site mod/admin)
 *   administer         canAdministerClub (same arms; the Discord webhook)
 *
 * The other three cover writes rules leave open to ANYONE, so nobody who has
 * them today loses them; a bound manager is added:
 *   moderate   member add/remove, join requests, comment/quote/rating deletes
 *   hostTools  pinning, starter questions
 *   setRoles   Make Mod / Remove Mod
 *
 * ⚠️ `archive` has no rules clause of its own. `archived` is an open field
 * because leaveClub writes it when the last member leaves, so this gate — the
 * one `allow delete` used for the button archiving replaced — is UI-only.
 *
 * @param {object|null} club
 * @param {{uid?: string|null, role?: string|null, siteRole?: string|null}} [viewer]
 *   role: the display-name role in this club; siteRole: 'admin'|'moderator'|null.
 */
export function clubPowers(club, { uid = null, role = null, siteRole = null } = {}) {
  const siteAdmin = siteRole === 'admin';
  const siteStaff = siteAdmin || siteRole === 'moderator';
  const displayHost = role === 'host';
  const displayMod = displayHost || role === 'moderator';

  const claimed = isClubClaimed(club);
  const manage = claimed && canManageClub(club, uid, siteAdmin);
  const archive = claimed ? manage : (displayHost || siteAdmin);
  const features = claimed ? manage : (displayMod || siteAdmin);
  const operate = claimed ? canOperateClub(club, uid, siteRole) : (displayMod || siteStaff);
  const administer = claimed ? canAdministerClub(club, uid, siteRole) : (displayMod || siteStaff);

  return {
    archive,
    joinMode: archive,
    features,
    operate,
    administer,
    moderate: displayMod || operate,
    hostTools: displayMod || features,
    setRoles: displayHost || archive,
  };
}

/**
 * What a refused host/mod of a CLAIMED club can do about it: sign in if there
 * is no live Google session (they may well be a manager), else ask someone who
 * can. There is deliberately no "get your account added" here: the only roster
 * control in the UI lets a site moderator add THEMSELVES, so nobody could act
 * on that ask.
 */
export function whoManagesClub(club, uid) {
  if (!uid) return 'Sign in with Google to use your manager role.';
  const names = Object.values((club && club.managerUids) || {})
    .map((m) => ((m && m.displayName) || '').trim())
    .filter(Boolean);
  const list = names.length ? names.join(', ') : "one of this club's managers";
  return `Ask ${list} or a site admin.`;
}

/**
 * Stamp the caller's uid into the club's manager roster ("secure your
 * role"). On an UNCLAIMED club this is the first-come-first-served claim,
 * open to anyone signed in — rules bind it to the caller's own uid, so this
 * can only ever add yourself. On a CLAIMED club only a site moderator or
 * admin may write the roster (not even an existing bound manager: that is
 * peer-escalation), so anyone arriving second is told who can make the change
 * for them rather than offered a retry.
 */
export async function claimManagerRole(db, clubId, uid, session, role) {
  if (!uid) {
    return { success: false, error: 'Sign in with Google to secure your role.' };
  }
  const r = role === 'moderator' ? 'moderator' : 'host';

  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    // POST /api/clubs/:clubId/managers/claim — the gate is the `claimManager`
    // RULE, not a floor: unclaimed is first-come-first-served to any live
    // session, claimed is moderator+ and never the club's own managers.
    //
    // ⚠️ Two things the browser-direct path could not do, and this one does:
    // the uid stamped is the TOKEN'S, so a claim can only ever name its
    // caller; and the write carries an updateTime precondition, so two people
    // claiming the same free club in the same second cannot both land — the
    // loser is told, in words, that somebody claimed it first.
    const result = await workerWrite('POST', `/api/clubs/${seg(clubId)}/managers/claim`, {
      role: r,
      displayName: session && session.displayName ? session.displayName : '',
    });
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  // The shadow report's outcome bit — see the `finally` below and
  // gate-shadow.js. Set on the ONE success path; every other exit leaves it
  // false, which is exactly what those exits are.
  let succeeded = false;
  try {
    await updateDoc(doc(db, col('clubs'), clubId), {
      ['managerUids.' + uid]: {
        role: r,
        displayName: session && session.displayName ? session.displayName : '',
        claimedAt: Date.now(),
      },
    });
    succeeded = true;
    return { success: true };
  } catch (e) {
    if (e && (e.code === 'permission-denied' || /permission/i.test(e.message || ''))) {
      return {
        success: false,
        error: 'This club already has a manager, so it cannot be claimed again. '
             + 'Ask that manager or a site admin to make the change for you.',
      };
    }
    return { success: false, error: describeActionError(e) };
  } finally {
    reportGate('club.claimManager', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

// ==================== Per-club Discord webhook ====================
//
// Clubs paste their OWN webhook URL so reminders/announcements post to a
// channel they own. A webhook URL is a capability — anyone holding it can
// post to that channel — so the full URL never lives on the world-readable
// club doc and is never rendered back after save. It goes in
// clubs/{id}/settings/discord, which rules make UNREADABLE to browsers
// (write-only, same pattern as pipeline_requests); the server-side Discord
// notifier reads it via the service account, which bypasses rules. The
// public club doc keeps only a masked tail (discordWebhookMask) for display.
//
// ⚠️ WHO MAY SET IT (2026-08-17, owner-approved): the club's OWN bound
// managers, plus any site moderator/admin — canAdministerClub. This is a
// club-scoped capability run by the people who run the club. It was briefly
// site-admin-only (2026-08-16 → 2026-08-17); see ADMINISTERED_CLUB_FIELDS
// above for why that did not survive contact with the soak.

const DISCORD_WEBHOOK_RE =
  /^https:\/\/(discord\.com|discordapp\.com)\/api\/webhooks\/\d+\/[\w-]+$/;

/** Client-side shape check for a Discord webhook URL. */
export function isValidDiscordWebhook(url) {
  return DISCORD_WEBHOOK_RE.test((url || '').trim());
}

/** Display-safe mask: last 4 characters only (e.g. "…f3Kq"). */
export function maskWebhookUrl(url) {
  const u = (url || '').trim();
  return u ? `…${u.slice(-4)}` : '';
}

/**
 * Save the club's Discord webhook (a club-manager action since 2026-08-17,
 * enforced in the UI and in firestore.rules — ADMINISTERED_CLUB_FIELDS).
 * Full URL -> write-only settings subdoc; masked tail -> club doc.
 */
export async function setClubDiscordWebhook(db, clubId, url, session) {
  const trimmed = (url || '').trim();
  if (!isValidDiscordWebhook(trimmed)) {
    return { success: false, error: 'That does not look like a Discord webhook URL (https://discord.com/api/webhooks/...).' };
  }

  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    // PUT /api/clubs/:clubId/webhook — one call replaces the two writes
    // below (the write-only settings subdoc, then the masked tail on the club
    // doc), which matters: the browser-direct pair can half-land, leaving the
    // real URL saved under a stale mask. Gate: administerClub, island-held.
    const result = await workerWrite('PUT', `/api/clubs/${seg(clubId)}/webhook`, {
      url: trimmed,
      displayName: session && session.displayName ? session.displayName : '',
    });
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    await setDoc(doc(db, col('clubs'), clubId, 'settings', 'discord'), {
      webhookUrl: trimmed,
      updatedBy: session && session.displayName ? session.displayName : '',
      updatedAt: serverTimestamp(),
    });
    await updateDoc(doc(db, col('clubs'), clubId), {
      discordWebhookMask: maskWebhookUrl(trimmed),
    });
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: "this club's manager role, or the site moderator role" }) };
  } finally {
    reportGate('club.setWebhook', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

/**
 * Remove the club's Discord webhook (a club-manager action since 2026-08-17,
 * enforced in the UI and in firestore.rules — ADMINISTERED_CLUB_FIELDS).
 */
export async function clearClubDiscordWebhook(db, clubId) {
  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    const result = await workerWrite('DELETE', `/api/clubs/${seg(clubId)}/webhook`);
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    await deleteDoc(doc(db, col('clubs'), clubId, 'settings', 'discord'));
    await updateDoc(doc(db, col('clubs'), clubId), { discordWebhookMask: '' });
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: "this club's manager role, or the site moderator role" }) };
  } finally {
    reportGate('club.clearWebhook', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

/**
 * Update club details. Any member may edit name/description/emoji;
 * joinMode ('open' | 'application') and the features map are manager
 * settings (enforced in the UI).
 */
export async function updateClubDetails(db, clubId, input) {
  const updates = {};
  if (input.name !== undefined) {
    const check = validateClubName(input.name);
    if (!check.valid) return { success: false, error: check.error };
    updates.name = input.name.trim();
  }
  if (input.description !== undefined) {
    const check = validateClubDescription(input.description);
    if (!check.valid) return { success: false, error: check.error };
    updates.description = input.description.trim();
  }
  if (input.emoji !== undefined) updates.emoji = input.emoji.trim() || '📚';
  if (input.avatarReadId !== undefined) updates.avatarReadId = input.avatarReadId;
  if (input.avatarCoverHref !== undefined) updates.avatarCoverHref = input.avatarCoverHref;
  if (input.promptsEnabled !== undefined) updates.promptsEnabled = !!input.promptsEnabled;
  if (input.joinMode !== undefined) {
    if (!['open', 'application'].includes(input.joinMode)) {
      return { success: false, error: 'Invalid join mode.' };
    }
    updates.joinMode = input.joinMode;
  }
  // Optional next meeting: millis epoch (null clears), free-form notes.
  if (input.nextMeetingAt !== undefined) {
    if (input.nextMeetingAt !== null && !Number.isFinite(input.nextMeetingAt)) {
      return { success: false, error: 'Invalid meeting time.' };
    }
    updates.nextMeetingAt = input.nextMeetingAt;
  }
  if (input.nextMeetingNotes !== undefined) {
    const notes = (input.nextMeetingNotes || '').trim();
    if (notes.length > 500) {
      return { success: false, error: 'Meeting notes must be 500 characters or less.' };
    }
    updates.nextMeetingNotes = notes;
  }
  // Feature toggles: a full map of boolean flags (callers pass current map
  // with the toggled keys merged in). Unknown keys are dropped so a stale
  // client can't stuff arbitrary data under `features`.
  if (input.features !== undefined) {
    if (!input.features || typeof input.features !== 'object') {
      return { success: false, error: 'Invalid features map.' };
    }
    const cleaned = {};
    for (const key of Object.keys(FEATURE_DEFAULTS)) {
      if (key in input.features) cleaned[key] = !!input.features[key];
    }
    updates.features = cleaned;
  }

  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    return _updateClubDetailsViaWorker(db, clubId, updates);
  }

  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    await updateDoc(doc(db, col('clubs'), clubId), updates);
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: "this club's manager role, or the site admin role" }) };
  } finally {
    // Phase 1 shadow (fire-and-forget): one report per gated TIER the update
    // touched, in the worker's vocabulary. Member-editable fields
    // (name/description/emoji/...) report nothing — they stay browser-direct.
    // ⚠️ Both tiers share ONE write, so both carry the SAME outcome — that is
    // accurate, not a shortcut: the single updateDoc either landed or did not.
    if (STRUCTURAL_CLUB_FIELDS.some((f) => f in updates)) {
      reportGate('club.updateStructural', { clubId, succeeded });
    }
    if (OPERATIONAL_CLUB_FIELDS.some((f) => f in updates)) {
      reportGate('club.setNextMeeting', { clubId, succeeded });
    }
  }
}

/**
 * Split a validated `updates` bag into the half the Worker gates and the half
 * that stays browser-direct.
 *
 * Exported because the split IS the contract worth pinning: getting it wrong
 * in either direction is a real bug — send a member-editable field and the
 * whole PATCH is refused ("… is not a worker-gated club field"), keep a gated
 * one on the direct path and Phase 3b's rules deploy will refuse it silently
 * the day it lands.
 *
 * @returns {{gated: object, direct: object}}
 */
export function splitClubUpdates(updates) {
  const gated = {};
  const direct = {};
  for (const key of Object.keys(updates || {})) {
    if (WORKER_PATCHABLE_CLUB_FIELDS.includes(key)) gated[key] = updates[key];
    else direct[key] = updates[key];
  }
  return { gated, direct };
}

/**
 * The Worker path for updateClubDetails.
 *
 * ⚠️ ONE EDIT BECOMES TWO WRITES, and that is inherent to the design rather
 * than a shortcut: §1 keeps the member-editable fields browser-direct, and
 * the Worker refuses them by name, so a modal save that renames a club AND
 * toggles a feature cannot be one call. The GATED half goes first, because it
 * is the half that can be refused — a manager without the role gets the
 * refusal with nothing at all applied, instead of a half-saved club whose
 * name changed and whose settings did not.
 *
 * ⚠️ If the gated half lands and the direct half then fails, the club is
 * left half-updated and the person is told so in words. That is strictly
 * better than the alternative orderings and no worse than today for the case
 * that matters (a single tier's edit is still a single write).
 */
async function _updateClubDetailsViaWorker(db, clubId, updates) {
  const { gated, direct } = splitClubUpdates(updates);

  if (Object.keys(gated).length > 0) {
    const result = await workerWrite('PATCH', `/api/clubs/${seg(clubId)}`, gated);
    if (!result.success) return { success: false, error: result.error };
  }
  if (Object.keys(direct).length > 0) {
    try {
      await updateDoc(doc(db, col('clubs'), clubId), direct);
    } catch (e) {
      const said = describeActionError(e, { need: 'permission to edit this club' });
      // ⚠️ The "which half saved" note is prepended OUTSIDE describeActionError
      // on purpose: it applies to a permission refusal and a network failure
      // just as much as to anything else, and describeActionError's `fallback`
      // is only consulted for the third case. A person told nothing but "you
      // don't have permission" would retry the whole modal and wonder why the
      // settings kept re-applying.
      return {
        success: false,
        error: Object.keys(gated).length > 0
          ? `The club settings were saved, but its name/description could not be. ${said} `
            + 'Reload the club and try that part again.'
          : said,
      };
    }
  }
  return { success: true };
}

/**
 * Fetch a single club by id. Returns null if it doesn't exist.
 */
export async function getClub(db, clubId) {
  const snap = await getDoc(doc(db, col('clubs'), clubId));
  return snap.exists() ? { id: snap.id, ...snap.data() } : null;
}

/**
 * Fetch a club's members.
 */
export async function getMembers(db, clubId) {
  const snap = await getDocs(collection(db, col('clubs'), clubId, 'members'));
  return snap.docs.map(d => ({ slug: d.id, ...d.data() }));
}

/**
 * Record that a member dismissed the "rate this book" nudge for a finished
 * read, so it stays dismissed across devices. Stored on the member doc; the
 * validClubMember rule allows extra fields (only displayName + role are
 * validated), so no rules change is needed.
 */
export async function dismissRateNudge(db, clubId, slug, readId) {
  try {
    const ref = doc(db, col('clubs'), clubId, 'members', slug);
    await updateDoc(ref, { dismissedRateNudges: arrayUnion(readId) });
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/**
 * Join a club. Idempotent — joining a club you're in succeeds without change.
 * Transactional so memberCount always matches memberSlugs.
 */
export async function joinClub(db, clubId, session) {
  if (!session || !session.displayName) {
    return { success: false, error: 'Sign in to join a club.' };
  }
  const slug = slugifyName(session.displayName);
  const clubRef = doc(db, col('clubs'), clubId);
  try {
    const alreadyMember = await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const data = clubSnap.data();
      const slugs = data.memberSlugs || [];
      if (slugs.includes(slug)) return true;
      tx.update(clubRef, { memberSlugs: [...slugs, slug], memberCount: slugs.length + 1 });
      return false;
    });
    if (!alreadyMember) {
      await setDoc(doc(db, col('clubs'), clubId, 'members', slug), {
        displayName: session.displayName,
        role: 'member',
        status: 'active',
        joinedAt: serverTimestamp(),
      });
    }
    return { success: true, clubId };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/**
 * Leave a club — anyone can, including the host. If the host leaves,
 * the next member alphabetically becomes host. If the last member
 * leaves, the club is archived in place (hidden from lists, fully
 * recoverable from the database).
 */
export async function leaveClub(db, clubId, session) {
  if (!session || !session.displayName) {
    return { success: false, error: 'Not signed in.' };
  }
  const slug = slugifyName(session.displayName);
  const clubRef = doc(db, col('clubs'), clubId);
  try {
    let outcome = 'left';
    await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const data = clubSnap.data();
      const slugs = (data.memberSlugs || []).filter(s => s !== slug);
      const invited = (data.invitedSlugs || []).filter(s => s !== slug);
      const updates = { memberSlugs: slugs, invitedSlugs: invited, memberCount: slugs.length };

      let newHostRef = null;
      let newHostData = null;
      if (data.hostSlug === slug) {
        if (slugs.length === 0) {
          updates.archived = true;
          updates.archivedAt = serverTimestamp();
          outcome = 'archived';
        } else {
          const newHostSlug = [...slugs].sort()[0];
          newHostRef = doc(db, col('clubs'), clubId, 'members', newHostSlug);
          const snap = await tx.get(newHostRef); // reads before writes
          newHostData = snap.exists() ? snap.data() : { displayName: newHostSlug };
          updates.hostSlug = newHostSlug;
          updates.hostDisplayName = newHostData.displayName || newHostSlug;
          outcome = 'transferred';
        }
      }
      tx.update(clubRef, updates);
      if (newHostRef) {
        tx.set(newHostRef, { ...newHostData, role: 'host' });
      }
    });
    await deleteDoc(doc(db, col('clubs'), clubId, 'members', slug));
    return { success: true, outcome };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/**
 * Remove a member from a club (host/moderator action, or self-leave).
 * Refuses to remove the host.
 */
export async function removeMemberBySlug(db, clubId, targetSlug) {
  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    // The Worker refuses the host with its own 409 "The host cannot be
    // removed." — the same sentence this function throws below, so the person
    // reads the same thing on either path.
    const result = await workerWrite(
      'DELETE',
      `/api/clubs/${seg(clubId)}/members/${seg(targetSlug)}`,
    );
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  const clubRef = doc(db, col('clubs'), clubId);
  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const data = clubSnap.data();
      if (data.hostSlug === targetSlug) {
        throw new Error('The host cannot be removed.');
      }
      const slugs = (data.memberSlugs || []).filter(s => s !== targetSlug);
      const invited = (data.invitedSlugs || []).filter(s => s !== targetSlug);
      tx.update(clubRef, { memberSlugs: slugs, invitedSlugs: invited, memberCount: slugs.length });
    });
    await deleteDoc(doc(db, col('clubs'), clubId, 'members', targetSlug));
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: 'the host or moderator role' }) };
  } finally {
    reportGate('club.removeMember', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

/**
 * Set a member's role ('moderator' or 'member'). Host-only action
 * (enforced in the UI); the host's own role cannot be changed.
 */
export async function setMemberRole(db, clubId, targetSlug, role) {
  if (role !== 'moderator' && role !== 'member') {
    return { success: false, error: 'Invalid role.' };
  }

  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    const result = await workerWrite(
      'PUT',
      `/api/clubs/${seg(clubId)}/members/${seg(targetSlug)}/role`,
      { role },
    );
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    const club = await getClub(db, clubId);
    if (!club) return { success: false, error: 'Club not found.' };
    if (club.hostSlug === targetSlug) {
      return { success: false, error: "The host's role cannot be changed." };
    }
    const memberRef = doc(db, col('clubs'), clubId, 'members', targetSlug);
    const memberSnap = await getDoc(memberRef);
    if (!memberSnap.exists()) return { success: false, error: 'Member not found.' };
    await setDoc(memberRef, { ...memberSnap.data(), role });
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: 'the host role' }) };
  } finally {
    reportGate('club.setMemberRole', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

// ==================== Join requests (application mode) ====================

/** Ask to join a club whose joinMode is 'application'. Idempotent. */
export async function requestToJoin(db, clubId, session) {
  if (!session || !session.displayName) {
    return { success: false, error: 'Sign in to request to join.' };
  }
  try {
    const slug = slugifyName(session.displayName);
    await setDoc(doc(db, col('clubs'), clubId, 'requests', slug), {
      displayName: session.displayName,
      requestedAt: serverTimestamp(),
    });
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/** Pending join requests for a club. */
export async function getRequests(db, clubId) {
  const snap = await getDocs(collection(db, col('clubs'), clubId, 'requests'));
  return snap.docs.map(d => ({ slug: d.id, ...d.data() }));
}

/** Accept a join request: the requester becomes an active member. */
export async function acceptRequest(db, clubId, targetSlug) {
  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    const result = await workerWrite(
      'POST',
      `/api/clubs/${seg(clubId)}/requests/${seg(targetSlug)}/accept`,
    );
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    const reqRef = doc(db, col('clubs'), clubId, 'requests', targetSlug);
    const reqSnap = await getDoc(reqRef);
    if (!reqSnap.exists()) return { success: false, error: 'Request not found.' };
    const displayName = reqSnap.data().displayName;

    const clubRef = doc(db, col('clubs'), clubId);
    await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const slugs = clubSnap.data().memberSlugs || [];
      if (!slugs.includes(targetSlug)) {
        tx.update(clubRef, { memberSlugs: [...slugs, targetSlug], memberCount: slugs.length + 1 });
      }
    });
    await setDoc(doc(db, col('clubs'), clubId, 'members', targetSlug), {
      displayName,
      role: 'member',
      status: 'active',
      joinedAt: serverTimestamp(),
    });
    await deleteDoc(reqRef);
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: 'the host or moderator role' }) };
  } finally {
    reportGate('club.acceptRequest', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

/** Reject (delete) a join request. */
export async function rejectRequest(db, clubId, targetSlug) {
  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    const result = await workerWrite(
      'DELETE',
      `/api/clubs/${seg(clubId)}/requests/${seg(targetSlug)}`,
    );
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    await deleteDoc(doc(db, col('clubs'), clubId, 'requests', targetSlug));
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: 'the host or moderator role' }) };
  } finally {
    reportGate('club.rejectRequest', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

// ==================== Invitations (manual add) ====================

/**
 * Manually add a user by display name. They land in an 'invited' state:
 * the club pins to the top of their My Clubs with accept/reject buttons.
 */
export async function inviteMember(db, clubId, displayName) {
  const name = (displayName || '').trim();
  if (name.length < 2) return { success: false, error: 'Enter a display name.' };
  const slug = slugifyName(name);

  if (flagEnabled('AUTH_ROUTES_CLUBS')) {
    // The Worker slugifies the name the same way (identity.js slugifyName,
    // copied verbatim into enforce-routes.ts) and answers the "already a
    // member" / "already invited" cases as worded 409s.
    const result = await workerWrite('POST', `/api/clubs/${seg(clubId)}/invites`, {
      displayName: name,
    });
    return result.success ? { success: true } : { success: false, error: result.error };
  }

  const clubRef = doc(db, col('clubs'), clubId);
  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const data = clubSnap.data();
      if ((data.memberSlugs || []).includes(slug)) throw new Error(`${name} is already a member.`);
      if ((data.invitedSlugs || []).includes(slug)) throw new Error(`${name} has already been invited.`);
      tx.update(clubRef, { invitedSlugs: [...(data.invitedSlugs || []), slug] });
      tx.set(doc(db, col('clubs'), clubId, 'members', slug), {
        displayName: name,
        role: 'member',
        status: 'invited',
        invitedAt: serverTimestamp(),
      });
    });
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: 'the host or moderator role' }) };
  } finally {
    reportGate('club.inviteMember', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}

/** Accept an invitation: invited -> active member. */
export async function acceptInvite(db, clubId, session) {
  if (!session || !session.displayName) return { success: false, error: 'Not signed in.' };
  const slug = slugifyName(session.displayName);
  const clubRef = doc(db, col('clubs'), clubId);
  try {
    await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const data = clubSnap.data();
      if (!(data.invitedSlugs || []).includes(slug)) throw new Error('No pending invitation.');
      const invited = data.invitedSlugs.filter(s => s !== slug);
      const slugs = (data.memberSlugs || []).includes(slug)
        ? data.memberSlugs
        : [...(data.memberSlugs || []), slug];
      tx.update(clubRef, { invitedSlugs: invited, memberSlugs: slugs, memberCount: slugs.length });
      tx.set(doc(db, col('clubs'), clubId, 'members', slug), {
        displayName: session.displayName,
        role: 'member',
        status: 'active',
        joinedAt: serverTimestamp(),
      });
    });
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/** Decline an invitation: removed entirely. */
export async function declineInvite(db, clubId, session) {
  if (!session || !session.displayName) return { success: false, error: 'Not signed in.' };
  const slug = slugifyName(session.displayName);
  const clubRef = doc(db, col('clubs'), clubId);
  try {
    await runTransaction(db, async (tx) => {
      const clubSnap = await tx.get(clubRef);
      if (!clubSnap.exists()) throw new Error('Club not found.');
      const data = clubSnap.data();
      tx.update(clubRef, { invitedSlugs: (data.invitedSlugs || []).filter(s => s !== slug) });
    });
    await deleteDoc(doc(db, col('clubs'), clubId, 'members', slug));
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e) };
  }
}

/**
 * Archive a club: hidden from every list, nothing deleted. The owner's rule
 * (2026-12-25) is that the site never hard-deletes a club, so this replaced
 * deleteClub — which wiped the member docs FIRST and could then be refused on
 * the club doc, leaving a club with no members.
 *
 * Same two fields leaveClub writes when the last member leaves. Always
 * browser-direct, whatever AUTH_ROUTES_CLUBS says: the Worker has no archive
 * route, and its DELETE /api/clubs/:clubId is a hard delete.
 *
 * ⚠️ Rules do not gate `archived` (see clubPowers), so the check is made here,
 * against a fresh read — the club may have been claimed since the page loaded.
 *
 * @param {object} viewer the same {uid, role, siteRole} clubPowers takes
 */
export async function archiveClub(db, clubId, viewer) {
  let succeeded = false; // the shadow report's outcome bit — see the finally
  try {
    const club = await getClub(db, clubId);
    if (!club) return { success: false, error: 'Club not found.' };
    if (!clubPowers(club, viewer).archive) {
      const who = isClubClaimed(club) ? whoManagesClub(club, viewer && viewer.uid) : 'Ask the host or a site admin.';
      return { success: false, error: `You can't archive this club. ${who}` };
    }
    if (!club.archived) {
      await updateDoc(doc(db, col('clubs'), clubId), {
        archived: true,
        archivedAt: serverTimestamp(),
      });
    }
    succeeded = true;
    return { success: true };
  } catch (e) {
    return { success: false, error: describeActionError(e, { need: "this club's manager role, or the site admin role" }) };
  } finally {
    // Still 'club.delete': the Worker's vocabulary has no archive action, and
    // this is the same gate (manageClub) being measured.
    reportGate('club.delete', { clubId, succeeded }); // Phase 1 shadow — fire-and-forget
  }
}
