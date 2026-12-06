// Test preload (`node --import`): every outbound network primitive throws and is counted; the count is printed to
// stderr on exit as `NET_TRAP_ATTEMPTS=<n>`. Used by w68_sui_offline_sample.test.mjs (not a test file itself).
import dgram from 'node:dgram';
import dns from 'node:dns';
import http from 'node:http';
import https from 'node:https';
import net from 'node:net';
import tls from 'node:tls';
import { syncBuiltinESMExports } from 'node:module';

let attempts = 0;
const trap = (name) => function networkTrap() {
  attempts += 1;
  throw new Error(`network trap: ${name}`);
};
globalThis.fetch = trap('fetch');
if (globalThis.WebSocket) globalThis.WebSocket = trap('WebSocket');
net.connect = trap('net.connect');
net.createConnection = trap('net.createConnection');
net.Socket.prototype.connect = trap('net.Socket.connect');
tls.connect = trap('tls.connect');
http.request = trap('http.request');
http.get = trap('http.get');
https.request = trap('https.request');
https.get = trap('https.get');
dns.lookup = trap('dns.lookup');
dns.resolve = trap('dns.resolve');
dns.promises.lookup = trap('dns.promises.lookup');
dgram.createSocket = trap('dgram.createSocket');
syncBuiltinESMExports();
process.on('exit', () => { process.stderr.write(`NET_TRAP_ATTEMPTS=${attempts}\n`); });
