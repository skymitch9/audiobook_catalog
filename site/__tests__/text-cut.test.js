// @vitest-environment jsdom
//
// The 2026-12-31 text cut: one pin per hand-written page proving the short
// version is the one that ships, plus the two owner decisions that changed
// what a person is told (11: claiming a club, 12: GABI's questions).
import { describe, it, expect, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

import { isClubClaimed, isManagerUid, canClaimManagerRole, whoManagesClub } from '../clubs.js';

const SITE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const page = (name) => readFileSync(path.join(SITE, name), 'utf-8').replace(/\r\n/g, '\n');

/** Source of `function name(...) { ... }` in a page, braces balanced. */
function fn(src, name) {
  const m = src.match(new RegExp(`(async )?function ${name}\\([^)]*\\)\\s*\\{`));
  if (!m) throw new Error(`no function ${name}()`);
  let depth = 0;
  for (let i = src.indexOf('{', m.index); i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(m.index, i + 1);
  }
  throw new Error(`unbalanced ${name}()`);
}

describe('each page ships the short version', () => {
  it.each([
    ['club.html', 'End for everyone', 'WHOLE CLUB'],
    ['club-read.html', 'Hide until members reach', 'spoilers ahead'],
    ['clubs.html', 'Sign in first', 'catalog page'],
    ['community.html', 'Couldn’t load members. Refresh.', 'reading right now'],
    ['admin.html', '▶ Run now', 'PIPELINE_TRIGGER_TOKEN'],
  ])('%s', (name, now, before) => {
    expect(page(name)).toContain(now);
    expect(page(name)).not.toContain(before);
  });

  it('the pages that share a module load the same copy of it', () => {
    const tokens = ['club.html', 'club-read.html', 'clubs.html']
      .flatMap((p) => [...page(p).matchAll(/club(?:s|-reads)\.js\?v=(\w+)/g)].map((m) => m[1]));
    expect(tokens).toHaveLength(5);
    expect(new Set(tokens).size).toBe(1);
  });
});

describe('decision 11: claiming a club nobody manages asks first', () => {
  const src = page('club.html');
  const text = src.match(/const CLAIM_CONFIRM = '([^']+)'/)[1];
  const UNCLAIMED = { name: 'C' };
  const CLAIMED = { name: 'C', managerUids: { boss: { role: 'host', displayName: 'Ana' } } };

  function mount({ club, siteRole = null, role = 'member', says = true }) {
    const env = {
      club, liveUid: 'me', clubId: 'c1', db: {}, session: { displayName: 'Me' },
      authResolved: true, CLAIM_CONFIRM: text,
      myRole: () => role, isMember: () => !!role, siteRoleName: () => siteRole,
      isClubClaimed, isManagerUid, canClaimManagerRole, whoManagesClub,
      escapeHtml: (s) => s,
      confirm: vi.fn(() => says),
      claimManagerRole: vi.fn(async () => ({ success: true })),
      reload: vi.fn(), showError: vi.fn(),
    };
    const make = new Function(...Object.keys(env),
      `${fn(src, 'renderClaimBanner')}; ${fn(src, 'claimClub')}; return { renderClaimBanner, claimClub };`);
    return { env, ...make(...Object.values(env)) };
  }

  it('says the approved words, and no banner sentence repeats them', () => {
    expect(text).toBe('Press this and you run the club. Only site staff can undo it.');
    const el = document.createElement('div');
    el.innerHTML = mount({ club: UNCLAIMED }).renderClaimBanner();
    expect(el.textContent.trim()).toBe('🔐 Become club manager');
  });

  it('No writes nothing; Yes claims', async () => {
    const no = mount({ club: UNCLAIMED, says: false });
    await no.claimClub({});
    expect(no.env.confirm).toHaveBeenCalledWith(text);
    expect(no.env.claimManagerRole).not.toHaveBeenCalled();

    const yes = mount({ club: UNCLAIMED });
    await yes.claimClub({});
    expect(yes.env.claimManagerRole).toHaveBeenCalledTimes(1);
  });

  it('site staff joining a club that has a manager is not asked, and gets its own label', async () => {
    const staff = mount({ club: CLAIMED, siteRole: 'admin' });
    expect(staff.renderClaimBanner()).toContain('Add my account');
    await staff.claimClub({});
    expect(staff.env.confirm).not.toHaveBeenCalled();
    expect(staff.env.claimManagerRole).toHaveBeenCalledTimes(1);
  });

  it('a host by name on a managed club is told who to ask, with no button', () => {
    const html = mount({ club: CLAIMED, role: 'host' }).renderClaimBanner();
    expect(html).toContain('Only managers run this club. Ask Ana or a site admin.');
    expect(html).not.toContain('<button');
  });
});

describe('decision 12: GABI’s questions names its one precondition', () => {
  it('says the approved words right beside the checkbox', () => {
    const doc = new DOMParser().parseFromString(page('club.html'), 'text/html');
    const field = doc.getElementById('feat-discord-questions').closest('.field');
    expect(field.querySelector('small').textContent)
      .toBe('GABI must already be in your Discord server.');
  });
});
