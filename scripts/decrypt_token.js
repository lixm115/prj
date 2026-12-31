#!/usr/bin/env node
/**
 * 在本机解密 WorkBuddy 桌面客户端的登录态，只把 accessToken 打印到 stdout。
 * 依赖 Node.js 内置 crypto，不需要任何第三方包。
 *
 * 密钥来源：环境变量 WORKBUDDY_AT_REST_SECRET_KEY（由 extract_at_rest_key.py 提供）
 * 输入文件：~/.workbuddy/auth/workbuddy-desktop.info 与 ~/.workbuddy/keyblob
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');

const HOME = process.env.WORKBUDDY_HOME || path.join(os.homedir(), '.workbuddy');
const INFO = path.join(HOME, 'auth', 'workbuddy-desktop.info');
const KEYBLOB = path.join(HOME, 'keyblob');

const u32 = n => { const b = Buffer.alloc(4); b.writeUInt32BE(n); return b; };
const lp = s => { const b = Buffer.from(s, 'utf8'); return Buffer.concat([u32(b.length), b]); };
const G = { file: 'WBEF1', field: 'WBEV1' };
const H = { file: 1, field: 2 };

function aad(keyId, suite, framing, scheme = 'sym-v1') {
  return Buffer.concat([
    Buffer.from('WB-AAD\0', 'ascii'), Buffer.from([1]),
    lp(G[framing]), lp(scheme), u32(suite), lp(keyId),
    Buffer.from([H[framing]]), Buffer.from([0]), Buffer.from([0]),
  ]);
}

function openEnvelope(env, key, keyId, framing) {
  const decipher = crypto.createDecipheriv(
    'aes-256-gcm', key, Buffer.from(env.nonce, 'base64'), { authTagLength: 16 }
  );
  decipher.setAAD(aad(keyId, env.suite || 1, framing, 'sym-v1'));
  decipher.setAuthTag(Buffer.from(env.authTag, 'base64'));
  return Buffer.concat([
    decipher.update(Buffer.from(env.ciphertext, 'base64')),
    decipher.final(),
  ]);
}

const keyId = buf => crypto.createHash('sha256').update(buf).digest('hex').slice(0, 16);

function decodeField(obj) {
  const env = JSON.parse(Buffer.from(obj.envelope, 'base64').toString('utf8'));
  return openEnvelope(env, protector, keyId(protector), 'field').toString('utf8');
}

const atRestSecretKey = (process.env.WORKBUDDY_AT_REST_SECRET_KEY || '').trim();
if (!atRestSecretKey) {
  console.error('ERROR: WORKBUDDY_AT_REST_SECRET_KEY 未设置');
  process.exit(1);
}

// 客户端 protector key = sha256(atRestSecretKey 的 UTF-8 字符串)
const protector = crypto.createHash('sha256').update(atRestSecretKey, 'utf8').digest();
const info = JSON.parse(fs.readFileSync(INFO, 'utf8'));
const tokenField = info.auth && info.auth.accessToken;
if (!tokenField || !tokenField.envelope) {
  console.error('ERROR: 登录态中找不到 auth.accessToken，请先在桌面客户端登录');
  process.exit(1);
}
const env = JSON.parse(Buffer.from(tokenField.envelope, 'base64').toString('utf8'));
if (env.keyId !== keyId(protector)) {
  console.error('ERROR: 密钥与登录态不匹配（keyId 不一致），请重新登录客户端后重试');
  process.exit(1);
}

// 校验 keyblob 可读性（当前版本 auth 字段直接用 protector 加密；keyblob 用于兼容旧版）
if (fs.existsSync(KEYBLOB)) {
  const blob = JSON.parse(fs.readFileSync(KEYBLOB, 'utf8'));
  const slot = (blob.slots || [])[0];
  if (slot && slot.wrapped) {
    const wrapped = JSON.parse(Buffer.from(slot.wrapped, 'base64').toString('utf8'));
    if (wrapped.keyId === keyId(protector)) {
      const master = openEnvelope(wrapped, protector, keyId(protector), 'file');
      if (keyId(master) !== blob.keyId) {
        console.error('ERROR: keyblob 校验失败');
        process.exit(1);
      }
      // 若某版本改用 master key 加密字段，则走 master 分支
      if (env.keyId === blob.keyId) {
        process.stdout.write(openEnvelope(env, master, blob.keyId, 'field').toString('utf8'));
        process.exit(0);
      }
    }
  }
}

process.stdout.write(decodeField(tokenField));
