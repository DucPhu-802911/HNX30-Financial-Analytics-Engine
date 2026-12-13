// Keep TypeScript build state in agent-log and prevent Vite from reading local env files.
const fs = require('node:fs');
const path = require('node:path');
const { syncBuiltinESMExports } = require('node:module');
const scratch = path.join(__dirname, 'typescript');
fs.mkdirSync(scratch, { recursive: true });
const writeFileSync = fs.writeFileSync;
fs.writeFileSync = function (file, ...args) {
  if (typeof file === 'string' && file.endsWith('.tsbuildinfo')) {
    file = path.join(scratch, path.basename(file));
  }
  return writeFileSync.call(this, file, ...args);
};
for (const method of ['statSync', 'readFileSync']) {
  const original = fs[method];
  fs[method] = function (file, ...args) {
    if (typeof file === 'string' && /^\.env(?:\.|$)/.test(path.basename(file))) {
      const error = new Error('Local env files are disabled for this build');
      error.code = 'ENOENT';
      throw error;
    }
    return original.call(this, file, ...args);
  };
}
syncBuiltinESMExports();
