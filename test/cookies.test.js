'use strict';

const assert = require('node:assert/strict');
const { parseCookieFile } = require('../cookies');

const now = Math.floor(Date.now() / 1000);
const future = now + 86400;

// --- Wrapper export shape: { cookies: [...], cookie_header: "..." } -------
// Fake values only; mirrors a real muse.ai export's structure (10 cookies,
// muse.ai / .muse.ai domains, hostOnly mix, sameSite strict/lax, session
// and expirationDate cookies, __Host- prefix).
{
  const names = [
    'wd', 'dpr', 'theme', 'datr', 'hatch_native_auth_temp',
    'hatch_native_auth_device', '_fbp', 'hatch_sess',
    '__Host-hatch_one_tap', 'hatch_vml',
  ];
  const wrapper = {
    cookies: names.map((name, i) => ({
      name,
      value: `fake-value-${i}`,
      domain: i % 2 ? '.muse.ai' : 'muse.ai',
      path: '/',
      secure: true,
      httpOnly: name.includes('hatch'),
      hostOnly: i % 2 === 0,
      sameSite: i % 3 === 0 ? 'strict' : 'lax',
      ...(i % 2 === 0
        ? { session: true }
        : { expirationDate: future }),
    })),
    cookie_header: names.map((name, i) => `${name}=fake-value-${i}`).join('; '),
  };
  const parsed = parseCookieFile(JSON.stringify(wrapper), now);
  assert.equal(parsed.format, 'JSON');
  assert.equal(parsed.totalParsed, 10);
  assert.equal(parsed.cookies.length, 10);
  assert.equal(parsed.skippedExpired, 0);
  assert.equal(parsed.skippedInvalid, 0);
  assert.deepEqual(parsed.domainCounts, { 'muse.ai': 10 });

  const byName = new Map(parsed.cookies.map((c) => [c.name, c]));
  // __Host- must be written host-only: no domain attribute, Secure, Path=/.
  const hostCookie = byName.get('__Host-hatch_one_tap');
  assert.equal(hostCookie.domain, undefined, '__Host- cookie must not carry a domain attribute');
  assert.equal(hostCookie.secure, true);
  assert.equal(hostCookie.path, '/');
  assert.equal(hostCookie.url, 'https://muse.ai/');
  // hostOnly cookies get no domain; domain cookies keep the leading dot.
  assert.equal(byName.get('wd').domain, undefined);
  assert.equal(byName.get('dpr').domain, '.muse.ai');
  // sameSite mapping preserved.
  assert.equal(byName.get('wd').sameSite, 'strict');
  assert.equal(byName.get('dpr').sameSite, 'lax');
  // Session cookies carry no expirationDate; persistent ones keep theirs.
  assert.equal(byName.get('wd').expirationDate, undefined);
  assert.equal(byName.get('dpr').expirationDate, future);
}

// --- __Host- with a dotted domain + hostOnly=false is still fixed up ------
{
  const parsed = parseCookieFile(JSON.stringify({
    cookies: [{
      name: '__Host-example',
      value: 'fake',
      domain: '.muse.ai',
      path: '/chat',
      secure: false,
      hostOnly: false,
      sameSite: 'lax',
      expirationDate: future,
    }],
  }), now);
  assert.equal(parsed.cookies.length, 1);
  const [cookie] = parsed.cookies;
  assert.equal(cookie.domain, undefined);
  assert.equal(cookie.secure, true, '__Host- forces Secure');
  assert.equal(cookie.path, '/', '__Host- forces Path=/');
  assert.equal(cookie.url, 'https://muse.ai/');
}

// --- cookie_header fallback when the array is missing/empty ---------------
{
  const parsed = parseCookieFile(JSON.stringify({
    cookies: [],
    cookie_header: 'hatch_sess=fake=with=equals; theme=dark; __Host-hatch_one_tap=fake2',
  }), now);
  assert.equal(parsed.cookies.length, 3);
  const byName = new Map(parsed.cookies.map((c) => [c.name, c]));
  assert.equal(byName.get('hatch_sess').value, 'fake=with=equals');
  assert.equal(byName.get('hatch_sess').url, 'https://muse.ai/');
  assert.equal(byName.get('hatch_sess').expirationDate, undefined, 'header cookies are session cookies');
  assert.equal(byName.get('__Host-hatch_one_tap').domain, undefined);
}

// --- Expired/invalid still skipped and counted -----------------------------
{
  const parsed = parseCookieFile(JSON.stringify([
    { name: 'old', value: 'fake', domain: 'muse.ai', path: '/', secure: true, expirationDate: now - 10 },
    { name: '', value: 'fake', domain: 'muse.ai', path: '/' },
    { name: 'ok', value: 'fake', domain: 'muse.ai', path: '/', secure: true, session: true, expirationDate: future },
  ]), now);
  assert.equal(parsed.cookies.length, 1);
  assert.equal(parsed.skippedExpired, 1);
  assert.equal(parsed.skippedInvalid, 1);
  assert.equal(parsed.cookies[0].expirationDate, undefined, 'session:true drops expirationDate');
}

console.log('COOKIES_TEST_OK');
