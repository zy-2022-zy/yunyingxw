import { appendFile, mkdir } from 'node:fs/promises';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { enqueueNotification, flushNotifications } from './notification-outbox.js';
import type { AppConfig } from './config.js';
import { limitWechatMarkdown } from './wechat-message.js';

export type RunLogStatus = 'PRECHECKED' | 'COMPLETED' | 'COMPLETED_WITH_ERRORS' | 'FAILED';

export type RunLogEntry = {
  version: 1;
  runId: string;
  command: 'batch' | 'run' | 'results' | 'generate-sedp' | 'service';
  mode: 'precheck' | 'submit' | 'results' | 'generate-sedp' | 'service';
  startedAt: string;
  finishedAt: string;
  status: RunLogStatus;
  batchId?: string;
  total?: number;
  succeeded?: number;
  failed?: number;
  skipped?: number;
  websiteTotal?: number;
  websiteSucceeded?: number;
  websiteFailed?: number;
  fileNames?: string[];
  failedFiles?: string[];
  failedDetails?: string[];
  resultPaths?: string[];
  error?: string;
};

export function newRunId(): string {
  return randomUUID();
}

export function formatLogTime(value: string): string {
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(new Date(value));
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day} ${values.hour}:${values.minute}:${values.second}`;
}

function statusText(status: RunLogStatus): string {
  return {
    PRECHECKED: '预检完成',
    COMPLETED: '报备完成',
    COMPLETED_WITH_ERRORS: '报备完成（有失败）',
    FAILED: '运行失败',
  }[status];
}

function modeText(mode: RunLogEntry['mode']): string {
  return {
    precheck: '批量预检',
    submit: '批量报备',
    results: '结果查询',
    'generate-sedp': '生成报备结果资料',
    service: '智能体服务',
  }[mode];
}

export function toChineseRunLog(entry: Omit<RunLogEntry, 'version'>): Record<string, unknown> {
  const isBatch = entry.command === 'batch';
  return {
    版本: 1,
    运行编号: entry.runId,
    执行命令: entry.command === 'batch' ? '批量报备' : entry.command,
    执行模式: modeText(entry.mode),
    开始时间: formatLogTime(entry.startedAt),
    结束时间: formatLogTime(entry.finishedAt),
    状态: statusText(entry.status),
    批次号: entry.batchId,
    文件总数: entry.total,
    上传完成文件数: isBatch ? entry.succeeded : undefined,
    上传失败文件数: isBatch ? entry.failed : undefined,
    门户处理总条数: entry.websiteTotal ?? (isBatch ? undefined : entry.total),
    门户通过条数: entry.websiteSucceeded ?? (isBatch ? undefined : entry.succeeded),
    门户驳回条数: entry.websiteFailed ?? (isBatch ? undefined : entry.failed),
    跳过文件数: entry.skipped,
    上传文件: entry.fileNames,
    失败文件: entry.failedFiles,
    失败明细: entry.failedDetails,
    报备结果资料: entry.resultPaths,
    错误摘要: entry.error,
  };
}

export function formatWechatMarkdown(entry: Omit<RunLogEntry, 'version'>): string {
  const isBatch = entry.command === 'batch';
  const lines = [
    '### 长沙移动报备运行结果',
    `运行编号：${entry.runId}`,
    `> 状态：<font color="${entry.status === 'FAILED' || entry.status === 'COMPLETED_WITH_ERRORS' ? 'warning' : 'info'}">${statusText(entry.status)}</font>`,
    `执行模式：${modeText(entry.mode)}`,
    `开始时间：${formatLogTime(entry.startedAt)}`,
    `结束时间：${formatLogTime(entry.finishedAt)}`,
    entry.batchId ? `批次号：${entry.batchId}` : undefined,
    // 文件维度与条数维度分开表述，避免「文件数」与「失败文件」并列时产生歧义：
    // 一个文件可能整体通过但部分条数被门户驳回。
    entry.total === undefined ? undefined : `${isBatch ? '文件总数' : '网站报备总条数'}：${entry.total}`,
    entry.succeeded === undefined ? undefined : `${isBatch ? '上传完成文件数' : '网站报备成功条数'}：${entry.succeeded}`,
    entry.failed === undefined ? undefined : `${isBatch ? '上传失败文件数' : '网站报备失败条数'}：${entry.failed}`,
    entry.websiteTotal === undefined ? undefined : `门户处理总条数：${entry.websiteTotal}`,
    entry.websiteSucceeded === undefined ? undefined : `门户通过条数：${entry.websiteSucceeded}`,
    entry.websiteFailed === undefined ? undefined : `门户驳回条数：${entry.websiteFailed}`,
    entry.skipped === undefined ? undefined : `跳过文件数：${entry.skipped}`,
    entry.fileNames?.length ? `上传文件：${entry.fileNames.join('、')}` : undefined,
    entry.failedFiles?.length ? `失败文件：${entry.failedFiles.join('、')}` : undefined,
    ...(entry.failedDetails?.length
      ? ['', '**失败明细：**', ...entry.failedDetails.map((detail) => `> ${detail}`)]
      : []),
    ...(entry.resultPaths?.length
      ? ['', '**报备结果资料：**', ...entry.resultPaths.map((item) => `> ${item}`)]
      : []),
    entry.error ? `错误摘要：${entry.error}` : undefined,
  ];
  return limitWechatMarkdown(lines.filter((line): line is string => Boolean(line)).join('\n'));
}

async function trySendWechatWorkLog(webhookUrl: string | undefined, entry: Omit<RunLogEntry, 'version'>): Promise<void> {
  if (!webhookUrl) return;
  try {
    const response = await fetch(webhookUrl, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ msgtype: 'markdown', markdown: { content: formatWechatMarkdown(entry) } }),
    });
    const result = await response.json() as { errcode?: number; errmsg?: string };
    if (!response.ok || result.errcode !== 0) {
      throw new Error(`企业微信机器人返回异常：HTTP ${response.status} ${result.errmsg ?? ''}`.trim());
    }
  } catch (error: unknown) {
    console.warn(`[企业微信日志] 发送失败：${error instanceof Error ? error.message : String(error)}`);
  }
}

export type AppendRunLogResult = {
  logged: boolean;
  webhookConfigured: boolean;
  sent: number;
  failed: number;
  pending: number;
};

/** 企微推送状态快照，供 CLI 明确告知用户消息是否送达。 */
export type NotificationState = {
  webhookConfigured: boolean;
  /** 本轮是否真的发起了推送。false 表示未配置或未满足推送条件。 */
  attempted: boolean;
  sent: number;
  failed: number;
  pending: number;
  /** 未推送的原因，便于向用户解释为什么没有收到消息。 */
  skippedReason?: string;
};

let lastNotificationState: NotificationState | undefined;

/** 最近一次推送状态，供 CLI 读取。 */
export function getLastNotificationState(): NotificationState | undefined {
  return lastNotificationState;
}

/** 覆盖最近一次推送状态（例如本轮判定为不推送时）。 */
export function setLastNotificationState(state: NotificationState | undefined): void {
  lastNotificationState = state;
}

/**
 * 追加一条本地运行日志。日志失败不能阻断报备主流程。
 * 返回推送统计，便于调用方向用户明确告知企微消息是否送达。
 */
export async function appendRunLog(stateDir: string, entry: Omit<RunLogEntry, 'version'>, config?: Pick<AppConfig, 'wechatWorkWebhookUrl'>): Promise<AppendRunLogResult> {
  const result: AppendRunLogResult = { logged: false, webhookConfigured: Boolean(config?.wechatWorkWebhookUrl), sent: 0, failed: 0, pending: 0 };
  try {
    await mkdir(stateDir, { recursive: true });
    const filePath = path.join(stateDir, 'run-log.ndjson');
    await appendFile(filePath, `${JSON.stringify(toChineseRunLog(entry))}\n`, 'utf8');
    result.logged = true;
  } catch (error: unknown) {
    console.warn(`[运行日志] 写入失败：${error instanceof Error ? error.message : String(error)}`);
  }
  // 未传 config 表示调用方主动跳过推送（例如门户仍在处理中），
  // 此时保留调用方记录的跳过原因，不覆盖推送状态。
  if (!config) return result;
  if (!config.wechatWorkWebhookUrl) {
    lastNotificationState = {
      webhookConfigured: false,
      attempted: false,
      sent: 0,
      failed: 0,
      pending: 0,
      skippedReason: '未配置企微机器人地址（WECHAT_WORK_WEBHOOK_URL），结果仅保存到本地运行日志。',
    };
    return result;
  }
  try {
    await enqueueNotification(stateDir, config.wechatWorkWebhookUrl, entry.runId, formatWechatMarkdown(entry));
    const flushed = await flushNotifications(stateDir, config.wechatWorkWebhookUrl, 10_000, entry.runId);
    result.sent = flushed.sent;
    result.failed = flushed.failed;
    result.pending = flushed.pending;
    if (flushed.failed > 0) {
      console.warn(`[企微推送] ${flushed.failed} 条消息未送达（网络或服务端异常），已保留在补发队列，下次运行自动重试。`);
    }
  } catch { console.warn('[企微补发] 无法保存或更新通知队列，请检查磁盘空间和权限。'); }
  lastNotificationState = {
    webhookConfigured: true,
    attempted: true,
    sent: result.sent,
    failed: result.failed,
    pending: result.pending,
  };
  return result;
}
