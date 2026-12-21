import { spawn } from 'node:child_process';
const windows = process.platform === 'win32';
const children = [
  spawn('uv', ['run', 'uvicorn', 'openmusic.main:app', '--host', '127.0.0.1', '--port', '8000'], { stdio: 'inherit', shell: windows }),
  spawn('pnpm', ['--filter', 'web', 'dev', '--host', '127.0.0.1'], { stdio: 'inherit', shell: windows }),
];
let stopping = false;
function stop(code = 0) {
  if (stopping) return;
  stopping = true;
  for (const child of children) { if (!child.killed) child.kill(); }
  process.exitCode = code;
}
for (const child of children) {
  child.on('error', (error) => { console.error(error); stop(1); });
  child.on('exit', (code) => stop(code ?? 1));
}
process.on('SIGINT', () => stop());
process.on('SIGTERM', () => stop());
