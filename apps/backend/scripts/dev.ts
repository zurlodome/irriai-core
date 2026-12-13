import path from 'node:path';

import { spawn } from 'bun';

const backendDirectory = path.resolve(import.meta.dir, '..');
const pythonDirectory = path.resolve(
	backendDirectory,
	'../../cli/.venv',
	process.platform === 'win32' ? 'Scripts' : 'bin',
);
const environment = { ...process.env };
const pathKey = Object.keys(environment).find((key) => key.toLowerCase() === 'path') ?? 'PATH';
environment[pathKey] = [pythonDirectory, environment[pathKey]].filter(Boolean).join(path.delimiter);

const child = spawn([process.execPath, '--watch', 'src/index.ts', ...process.argv.slice(2)], {
	cwd: backendDirectory,
	env: environment,
	stdin: 'inherit',
	stdout: 'inherit',
	stderr: 'inherit',
});

for (const signal of ['SIGINT', 'SIGTERM'] as const) {
	process.on(signal, () => child.kill(signal));
}

process.exitCode = await child.exited;
