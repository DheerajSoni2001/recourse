// node load/http.mjs write|read SECONDS CONNECTIONS OFFSET: closed-loop HTTP load against a database filled by load.scale.
// "write" opens a new dispute per request; "read" fetches a random existing dispute as its owner.
import http from 'node:http';
import { createHash, createHmac } from 'node:crypto';

const [mode, seconds, connections, offset] = [process.argv[2], +process.argv[3], +process.argv[4], +(process.argv[5] || 0)];
const agent = new http.Agent({ keepAlive: true, maxSockets: connections });
const uuid = (s) => createHash('md5').update(s).digest('hex').replace(/^(.{8})(.{4})(.{4})(.{4})/, '$1-$2-$3-$4-');
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
const token = (sub) => {
  const head = b64({ alg: 'HS256', typ: 'JWT' }) + '.' + b64({ sub, role: 'customer', exp: Math.floor(Date.now() / 1000) + 900 });
  return head + '.' + createHmac('sha256', process.env.JWT_SECRET).update(head).digest('base64url');
};
let next = offset, times = [], codes = {}, recording = false;
function once() {
  const i = mode === 'write' ? ++next : 1 + Math.floor(Math.random() * 1e6);
  const body = mode === 'write' ? JSON.stringify({ payment_id: uuid('p' + i), reason: 'not_delivered',
    message: 'My parcel never arrived', amount_paise: 49900 }) : null;
  const headers = { Authorization: 'Bearer ' + token('c' + (i % 200000)) };
  if (body) Object.assign(headers, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body), 'Idempotency-Key': `http-${offset}-${i}` });
  const started = performance.now();
  return new Promise((done) => {
    const request = http.request({ host: '127.0.0.1', port: 8077, agent, method: body ? 'POST' : 'GET',
      timeout: 5000, path: body ? '/disputes' : '/disputes/' + uuid('d' + i), headers }, (r) => {
      r.resume(); r.on('end', () => { if (recording) { times.push(performance.now() - started); codes[r.statusCode] = (codes[r.statusCode] || 0) + 1; } done(); });
    });
    request.on('error', () => { if (recording) codes.error = (codes.error || 0) + 1; done(); });
    request.on('timeout', () => request.destroy(new Error('timeout')));
    request.end(body);
  });
}
const end = performance.now() + (seconds + 2) * 1000;
setTimeout(() => { recording = true; }, 2000); // warm up first
await Promise.all(Array.from({ length: connections }, async () => { while (performance.now() < end) await once(); }));
times.sort((a, b) => a - b);
const p = (q) => times[Math.floor(times.length * q)].toFixed(1);
console.log(JSON.stringify({ mode, connections, per_second: Math.round(times.length / seconds), p50: p(0.5), p95: p(0.95), p99: p(0.99), codes }));
process.exit(0);
