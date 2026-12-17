'use strict';

/**
 * Cookie file parsing for local import.
 * Values stay in the main process; only counts/domains are sent to the UI.
 */

function normalizeSameSite(value) {
  if (!value) return undefined;
  const text = String(value).toLowerCase().replace(/[\s-]/g, '_');
  if (text === 'no_restriction' || text === 'none') return 'no_restriction';
  if (text === 'lax') return 'lax';
  if (text === 'strict') return 'strict';
  return undefined;
}

function normalizeExpiration(value) {
  if (value === undefined || value === null || value === '' || value === 0 || value === '0') {
    return undefined; // session cookie
  }
  let seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds <= 0) return undefined;
  if (seconds > 1e12) seconds = Math.floor(seconds / 1000); // milliseconds
  return Math.floor(seconds);
}

function normalizeCookie(raw, nowSeconds) {
  const name = String(raw.name || '').trim();
  const value = raw.value === undefined || raw.value === null ? '' : String(raw.value);
  let domain = String(raw.domain || '').trim().toLowerCase();
  const path = String(raw.path || '/').trim() || '/';
  if (!name || !domain || !path.startsWith('/')) return { error: 'invalid' };
  const hostOnly = Boolean(raw.hostOnly);
  const bareDomain = domain.replace(/^\./, '');
  if (!/^[a-z0-9.-]+$/i.test(bareDomain) || !bareDomain.includes('.')) {
    // Allow localhost for completeness, reject other malformed domains.
    if (bareDomain !== 'localhost') return { error: 'invalid' };
  }
  // Session cookies (session:true or no expiry) must be written without an
  // expirationDate, otherwise Electron/Chromium may reject or persist them
  // differently than the exporting browser did.
  const expirationDate = raw.session === true
    ? undefined
    : normalizeExpiration(raw.expirationDate ?? raw.expires ?? raw.expiry ?? raw.expiration);
  if (expirationDate && expirationDate <= nowSeconds) return { error: 'expired' };
  // __Host- prefix rules (RFC 6265bis): Secure, Path=/, and NO Domain
  // attribute (host-only). Passing domain to Electron cookies.set makes
  // Chromium reject the cookie, which silently breaks the login session.
  const isHostPrefix = name.startsWith('__Host-');
  const isSecurePrefix = name.startsWith('__Secure-');
  const secure = Boolean(raw.secure) || isHostPrefix || isSecurePrefix;
  const effectivePath = isHostPrefix ? '/' : path;
  const cookie = {
    name,
    value,
    url: `${secure ? 'https' : 'http'}://${bareDomain}${effectivePath}`,
    path: effectivePath,
    secure,
    httpOnly: Boolean(raw.httpOnly),
  };
  if (!hostOnly && !isHostPrefix) cookie.domain = domain.startsWith('.') ? domain : `.${bareDomain}`;
  if (expirationDate) cookie.expirationDate = expirationDate;
  const sameSite = normalizeSameSite(raw.sameSite);
  if (sameSite) cookie.sameSite = sameSite;
  return { cookie, domain: bareDomain };
}

function parseCookieHeader(header, fallbackDomain) {
  // "name=value; name2=value2" — no domain/path/expiry metadata available.
  const cookies = [];
  for (const part of String(header || '').split(';')) {
    const eq = part.indexOf('=');
    if (eq <= 0) continue;
    const name = part.slice(0, eq).trim();
    let value = part.slice(eq + 1).trim();
    if (value.length >= 2 && value.startsWith('"') && value.endsWith('"')) {
      value = value.slice(1, -1);
    }
    if (!name) continue;
    cookies.push({
      name,
      value,
      domain: fallbackDomain,
      path: '/',
      secure: true,
      httpOnly: false,
      hostOnly: true,
      session: true,
    });
  }
  return cookies;
}

function parseJsonCookies(content) {
  const parsed = JSON.parse(content);
  const list = Array.isArray(parsed) ? parsed : parsed.cookies;
  if (!Array.isArray(list) || !list.length) {
    // Wrapper exports like { cookies: [...], cookie_header: "a=b; c=d" }:
    // fall back to the header string when the array is missing/empty. The
    // header carries no domain, so use the wrapper's domain/url if given,
    // else muse.ai (this importer's purpose); __Host- rules still apply.
    const header = !Array.isArray(parsed) && typeof parsed.cookie_header === 'string'
      ? parsed.cookie_header
      : '';
    if (header.trim()) {
      let fallbackDomain = 'muse.ai';
      const hinted = !Array.isArray(parsed) && (parsed.domain || parsed.host || parsed.url || parsed.origin);
      if (hinted) {
        try {
          fallbackDomain = new URL(String(hinted).includes('://') ? String(hinted) : `https://${hinted}`).hostname;
        } catch { /* keep muse.ai */ }
      }
      return parseCookieHeader(header, fallbackDomain);
    }
    throw new Error('JSON 中没有 Cookie 数组');
  }
  return list.map((item) => ({
    name: item.name,
    value: item.value,
    domain: item.domain,
    path: item.path,
    secure: item.secure,
    httpOnly: item.httpOnly,
    sameSite: item.sameSite,
    expirationDate: item.expirationDate ?? item.expires,
    hostOnly: item.hostOnly,
    session: item.session,
  }));
}

function parseNetscapeCookies(content) {
  const cookies = [];
  for (const rawLine of content.split(/\r?\n/)) {
    let line = rawLine.trimEnd();
    if (!line.trim()) continue;
    let httpOnly = false;
    if (line.startsWith('#HttpOnly_')) {
      httpOnly = true;
      line = line.slice('#HttpOnly_'.length);
    } else if (line.startsWith('#')) {
      continue;
    }
    const parts = line.split('\t');
    if (parts.length < 7) {
      cookies.push({ invalidLine: true });
      continue;
    }
    const [domain, includeSubdomains, path, secure, expiration, name, ...valueParts] = parts;
    cookies.push({
      name,
      value: valueParts.join('\t'),
      domain,
      path,
      secure: /^true$/i.test(secure),
      httpOnly,
      expirationDate: expiration,
      hostOnly: !/^true$/i.test(includeSubdomains),
    });
  }
  return cookies;
}

function parseCookieFile(content, nowSeconds = Math.floor(Date.now() / 1000)) {
  const text = String(content || '').trim();
  if (!text) throw new Error('Cookie 文件为空');
  let rawCookies;
  let format;
  if (text.startsWith('[') || text.startsWith('{')) {
    rawCookies = parseJsonCookies(text);
    format = 'JSON';
  } else {
    rawCookies = parseNetscapeCookies(text);
    format = 'Netscape cookies.txt';
  }
  const cookies = [];
  const domainCounts = {};
  let skippedExpired = 0;
  let skippedInvalid = 0;
  for (const raw of rawCookies) {
    if (raw.invalidLine) {
      skippedInvalid += 1;
      continue;
    }
    const result = normalizeCookie(raw, nowSeconds);
    if (result.error === 'expired') {
      skippedExpired += 1;
    } else if (result.error) {
      skippedInvalid += 1;
    } else {
      cookies.push(result.cookie);
      domainCounts[result.domain] = (domainCounts[result.domain] || 0) + 1;
    }
  }
  return {
    format,
    cookies,
    domainCounts,
    totalParsed: rawCookies.length,
    skippedExpired,
    skippedInvalid,
  };
}

module.exports = { parseCookieFile, normalizeCookie, parseCookieHeader };
