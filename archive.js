'use strict';

/**
 * Minimal ZIP reader for cookie archives. Supports stored and deflated
 * entries, skips OS junk files and enforces size/count limits. No extraction
 * to disk: callers receive entry names and raw buffers in memory.
 */

const zlib = require('node:zlib');

const MAX_FILE_BYTES = 5 * 1024 * 1024;
const MAX_TOTAL_BYTES = 64 * 1024 * 1024;
const MAX_ENTRIES = 500;

function isJunkEntry(name) {
  const clean = String(name || '').replace(/\\/g, '/');
  const parts = clean.split('/').filter(Boolean);
  if (!parts.length) return true;
  if (parts.some((part) => part === '__MACOSX' || part === '.DS_Store')) return true;
  const base = parts[parts.length - 1];
  if (base.startsWith('._')) return true;
  return false;
}

function readZipEntries(buffer, options = {}) {
  const maxFileBytes = options.maxFileBytes || MAX_FILE_BYTES;
  const maxTotalBytes = options.maxTotalBytes || MAX_TOTAL_BYTES;
  const maxEntries = options.maxEntries || MAX_ENTRIES;
  if (!Buffer.isBuffer(buffer) || buffer.length < 22) throw new Error('ZIP 文件为空或已损坏');

  // Locate End Of Central Directory (possibly followed by a comment).
  const minPos = Math.max(0, buffer.length - 65557);
  let eocd = -1;
  for (let i = buffer.length - 22; i >= minPos; i -= 1) {
    if (buffer.readUInt32LE(i) === 0x06054b50) {
      const commentLength = buffer.readUInt16LE(i + 20);
      if (i + 22 + commentLength === buffer.length) { eocd = i; break; }
    }
  }
  if (eocd < 0) throw new Error('不是有效的 ZIP 压缩包');
  const totalEntries = buffer.readUInt16LE(eocd + 10);
  const cdSize = buffer.readUInt32LE(eocd + 12);
  const cdOffset = buffer.readUInt32LE(eocd + 16);
  if (totalEntries === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) {
    throw new Error('暂不支持 ZIP64 压缩包');
  }
  if (totalEntries > maxEntries) throw new Error(`压缩包内文件过多（超过 ${maxEntries} 个）`);
  if (cdOffset + cdSize > buffer.length) throw new Error('ZIP 目录损坏');

  const files = [];
  const skipped = [];
  let total = 0;
  let pos = cdOffset;
  for (let count = 0; count < totalEntries; count += 1) {
    if (pos + 46 > buffer.length || buffer.readUInt32LE(pos) !== 0x02014b50) {
      throw new Error('ZIP 目录损坏');
    }
    const flags = buffer.readUInt16LE(pos + 8);
    const method = buffer.readUInt16LE(pos + 10);
    const compressedSize = buffer.readUInt32LE(pos + 20);
    const uncompressedSize = buffer.readUInt32LE(pos + 24);
    const nameLen = buffer.readUInt16LE(pos + 28);
    const extraLen = buffer.readUInt16LE(pos + 30);
    const commentLen = buffer.readUInt16LE(pos + 32);
    const localOffset = buffer.readUInt32LE(pos + 42);
    const nameBuf = buffer.subarray(pos + 46, pos + 46 + nameLen);
    const name = (flags & 0x800 ? nameBuf.toString('utf8') : nameBuf.toString('latin1')).replace(/\\/g, '/');
    pos += 46 + nameLen + extraLen + commentLen;

    if (!name || name.endsWith('/')) continue;
    if (isJunkEntry(name)) { skipped.push({ name, reason: 'junk-file' }); continue; }
    if (flags & 0x1) { skipped.push({ name, reason: 'encrypted' }); continue; }
    if (uncompressedSize > maxFileBytes || compressedSize > maxFileBytes * 2) {
      skipped.push({ name, reason: 'too-large' });
      continue;
    }
    if (method !== 0 && method !== 8) {
      skipped.push({ name, reason: 'unsupported-compression' });
      continue;
    }
    if (localOffset + 30 > buffer.length || buffer.readUInt32LE(localOffset) !== 0x04034b50) {
      skipped.push({ name, reason: 'bad-local-header' });
      continue;
    }
    const localNameLen = buffer.readUInt16LE(localOffset + 26);
    const localExtraLen = buffer.readUInt16LE(localOffset + 28);
    const dataStart = localOffset + 30 + localNameLen + localExtraLen;
    if (dataStart + compressedSize > buffer.length) {
      skipped.push({ name, reason: 'truncated' });
      continue;
    }
    const compressed = buffer.subarray(dataStart, dataStart + compressedSize);
    let data;
    try {
      data = method === 0
        ? Buffer.from(compressed)
        : zlib.inflateRawSync(compressed, { maxOutputLength: maxFileBytes });
    } catch {
      skipped.push({ name, reason: 'decompress-failed' });
      continue;
    }
    if (data.length > maxFileBytes) { skipped.push({ name, reason: 'too-large' }); continue; }
    if (total + data.length > maxTotalBytes) {
      skipped.push({ name, reason: 'archive-too-large' });
      continue;
    }
    total += data.length;
    files.push({ name, data });
  }
  return { files, skipped, totalBytes: total };
}

module.exports = { readZipEntries, MAX_FILE_BYTES, MAX_TOTAL_BYTES, MAX_ENTRIES };
