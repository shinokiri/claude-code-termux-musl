import fs from 'node:fs';

const state = globalThis[Symbol.for('claude-termux.privacy.v1')];
const ready = state?.ready === true;
if (process.env.PRIVACY_STARTUP_REPORT) {
  fs.writeFileSync(process.env.PRIVACY_STARTUP_REPORT, JSON.stringify({
    mode: process.env.CLAUDE_TERMUX_PRIVACY_ACTIVE, ready, version: state?.version ?? null,
  }));
} else {
  console.log(JSON.stringify({ ready }));
  process.exit(0);
}
