'use strict';

const assert = require('node:assert/strict');
const zlib = require('node:zlib');
const { readZipEntries } = require('../archive');
const { parseCookieFile } = require('../cookies');

function buildZip(entries) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const entry of entries) {
    const name = Buffer.from(entry.name, 'utf8');
    const data = Buffer.from(entry.data);
    const method = entry.deflate ? 8 : 0;
    const compressed = method === 8 ? zlib.deflateRawSync(data) : data;
    const flags = 0x800;
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(flags, 6);
    local.writeUInt16LE(method, 8);
    local.writeUInt32LE(0, 14);
    local.writeUInt32LE(compressed.length, 18);
    local.writeUInt32LE(data.length, 22);
    local.writeUInt16LE(name.length, 26);
    local.writeUInt16LE(0, 28);
    locals.push(local, name, compressed);

    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(flags, 8);
    central.writeUInt16LE(method, 10);
    central.writeUInt32LE(0, 16);
    central.writeUInt32LE(compressed.length, 20);
    central.writeUInt32LE(data.length, 24);
    central.writeUInt16LE(name.length, 28);
    central.writeUInt32LE(offset, 42);
    centrals.push(central, name);
    offset += local.length + name.length + compressed.length;
  }
  const cd = Buffer.concat(centrals);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(cd.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);
  return Buffer.concat([...locals, cd, eocd]);
}

const cookieText = '# Netscape HTTP Cookie File\n.muse.ai\tTRUE\t/\tTRUE\t4102444800\tsession\tone\n';
const cookieJson = JSON.stringify([
  { name: 'session', value: 'two', domain: '.muse.ai', path: '/', secure: true, httpOnly: true, expirationDate: 4102444800 },
]);

const zip = buildZip([
  { name: 'cookies/account-one.txt', data: cookieText, deflate: true },
  { name: 'cookies/account-two.json', data: cookieJson, deflate: false },
  { name: '__MACOSX/._account-one.txt', data: 'junk' },
  { name: 'folder/', data: '' },
]);

const result = readZipEntries(zip);
assert.equal(result.files.length, 2);
assert.equal(result.files[0].name, 'cookies/account-one.txt');
assert.equal(result.files[1].name, 'cookies/account-two.json');
assert.equal(parseCookieFile(result.files[0].data.toString('utf8')).cookies.length, 1);
assert.equal(parseCookieFile(result.files[1].data.toString('utf8')).cookies[0].value, 'two');
assert.ok(result.skipped.some((item) => item.name.includes('__MACOSX')));
assert.equal(result.totalBytes, Buffer.byteLength(cookieText) + Buffer.byteLength(cookieJson));

assert.throws(() => readZipEntries(Buffer.from('not a zip')), /ZIP|损坏/);
assert.throws(() => readZipEntries(zip, { maxEntries: 1 }), /过多/);

// Size cap skips oversized entries instead of inflating them unbounded.
const oversized = readZipEntries(zip, { maxFileBytes: 10 });
assert.equal(oversized.files.length, 0);
assert.ok(oversized.skipped.some((item) => item.reason === 'too-large'));

console.log('ARCHIVE_TEST_OK');
