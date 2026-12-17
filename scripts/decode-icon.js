// The packaging icon is committed as base64 text (build/icon.png.b64) so
// the repository stays text-only for API-based pushes; decode it to the
// PNG electron-builder expects before packaging.
const fs = require('node:fs');
const path = require('node:path');

const source = path.join(__dirname, '..', 'build', 'icon.png.b64');
const target = path.join(__dirname, '..', 'build', 'icon.png');
const encoded = fs.readFileSync(source, 'utf8').replace(/\s+/g, '');
fs.writeFileSync(target, Buffer.from(encoded, 'base64'));
console.log(`icon decoded: ${target}`);
