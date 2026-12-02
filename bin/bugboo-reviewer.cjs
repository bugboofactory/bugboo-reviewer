#!/usr/bin/env node
const { spawn } = require('node:child_process');
const path = require('node:path');

const python = process.env.BUGBOO_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const launcher = path.join(__dirname, '..', 'src', 'bugboo_reviewer', '_launch.py');
const child = spawn(python, ['-I', launcher, ...process.argv.slice(2)], { stdio: 'inherit' });

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => child.kill(signal));
}
child.on('error', (error) => {
  console.error(`Cannot start Python: ${error.message}. Set BUGBOO_PYTHON to a Python 3.10+ executable.`);
  process.exitCode = 1;
});
child.on('exit', (code, signal) => {
  process.exitCode = code ?? (signal === 'SIGINT' ? 130 : 1);
});
