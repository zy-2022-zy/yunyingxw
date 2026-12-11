import { mkdir, readFile, readdir, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { limitWechatMarkdown } from './wechat-message.js';

type Message = { id: string; content: string; target: string; attempts: number; nextAttempt: number; sentAt?: string; lastError?: string };
async function save(file: string, message: Message): Promise<void> {
  const temp = `${file}.${randomUUID()}.tmp`;
  await writeFile(temp, JSON.stringify(message), 'utf8');
  await rename(temp, file);
}
const targetKey = (url: string) => createHash('sha256').update(url).digest('hex');

export async function enqueueNotification(stateDir: string, url: string, id: string, content: string): Promise<void> {
  const dir = path.join(stateDir, 'notification-outbox');
  await mkdir(dir, { recursive: true });
  const file = path.join(dir, `${createHash('sha256').update(id).digest('hex')}.json`);
  try { await readFile(file); return; } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
  await save(file, { id, content, target: targetKey(url), attempts: 0, nextAttempt: 0 });
}

export type NotificationFlushResult = {
  sent: number;
  failed: number;
  pending: number;
};

export async function flushNotifications(stateDir: string, url?: string, timeoutMs = 10_000, preferredId?: string): Promise<NotificationFlushResult> {
  const result: NotificationFlushResult = { sent: 0, failed: 0, pending: 0 };
  if (!url) return result;
  const dir = path.join(stateDir, 'notification-outbox');
  const names = await readdir(dir).catch(() => [] as string[]);
  let count = 0;
  const preferredFile = preferredId ? `${createHash('sha256').update(preferredId).digest('hex')}.json` : undefined;
  for (const name of names.sort((a, b) => a === b ? 0 : a === preferredFile ? -1 : b === preferredFile ? 1 : a.localeCompare(b))) {
    if (!name.endsWith('.json')) continue;
    const file = path.join(dir, name);
    let message: Message;
    try { message = JSON.parse(await readFile(file, 'utf8')); } catch { console.warn('[企微补发] 记录损坏，保留待排查。'); continue; }
    if (message.sentAt || message.target !== targetKey(url)) continue;
    if (message.nextAttempt > Date.now()) { result.pending++; continue; }
    if (++count > 5) break;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' }, signal: controller.signal,
        body: JSON.stringify({ msgtype: 'markdown', markdown: { content: limitWechatMarkdown(message.content) } }) });
      const result2 = await response.json() as { errcode?: number; errmsg?: string };
      if (!response.ok || result2.errcode !== 0) throw new Error(`HTTP ${response.status}，errcode=${result2.errcode ?? '未知'}，${result2.errmsg ?? '企微未确认接收'}`);
      message.sentAt = new Date().toISOString();
      message.lastError = undefined;
      result.sent++;
      console.log(`[企微推送] 运行 ${message.id} 已确认发送成功。`);
    } catch (error: unknown) {
      // 网络异常或服务端错误可能含 URL，落盘和控制台均隐藏机器人凭据。
      message.lastError = String(error instanceof Error ? error.message : error)
        .replace(/https?:\/\/[^\s"'<>]+/gi, '[地址已隐藏]')
        .replace(/key=[^\s&,;]+/gi, 'key=[已隐藏]').slice(0, 500);
      message.attempts++;
      message.nextAttempt = Date.now() + Math.min(3600_000, 30_000 * 2 ** Math.min(message.attempts - 1, 7));
      result.failed++;
      console.warn(`[企微补发] 运行 ${message.id} 发送未确认：${message.lastError}；已保留，下次启动重试。`);
    } finally { clearTimeout(timer); }
    await save(file, message);
  }
  return result;
}
