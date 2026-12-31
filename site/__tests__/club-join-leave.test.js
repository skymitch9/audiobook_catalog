/**
 * Joining a club is one press; leaving always asks first
 * (owner, 2026-12-31: "joining a club is fine as 1 click, leaving needs multiple").
 */
import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

const html = readFileSync(new URL('../club.html', import.meta.url), 'utf8');
const handler = (id) => {
  const start = html.indexOf(`document.getElementById('${id}')`);
  expect(start, `${id} is on the club page`).toBeGreaterThan(-1);
  return html.slice(start, html.indexOf('const archiveBtn', start)).split(/\n\s*const \w+Btn = /)[0];
};

describe('joining and leaving a club', () => {
  it('joins on one press', () => {
    const body = handler('join-btn');
    expect(body).toContain('joinClub(');
    expect(body).not.toContain('confirm(');
  });

  it('asks before leaving, and stops when the answer is no', () => {
    const body = handler('leave-btn');
    const ask = body.search(/if \(!confirm\(msg\)\) return;/);
    expect(ask).toBeGreaterThan(-1);
    expect(body.indexOf('leaveClub(')).toBeGreaterThan(ask);
  });
});
