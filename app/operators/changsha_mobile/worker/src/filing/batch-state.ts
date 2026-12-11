import { createHash } from 'node:crypto';
import { mkdir, readdir, readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { readFilingState } from './state.js';

export type BatchItemStatus = 'PENDING' | 'VALIDATION_FAILED' | 'SUBMITTED' | 'PROCESSING' | 'COMPLETED' | 'FAILED' | 'SKIPPED';
export type BatchStateStatus = 'PRECHECKED' | 'RUNNING' | 'COMPLETED' | 'COMPLETED_WITH_ERRORS';

export type BatchItemState = {
  originalSourcePath?: string;
  parentSourcePath?: string;
  splitPart?: { index: number; total: number; sizeBytes: number };
  fileName: string;
  sourcePath: string;
  sha256?: string;
  dataRows?: number;
  status: BatchItemStatus;
  batchId?: string;
  total?: number;
  succeeded?: number;
  failed?: number;
  downloadPath?: string;
  failureExportPath?: string;
  failureExportBatchId?: string;
  sedpPath?: string;
  lastError?: string;
  reportPath?: string;
  updatedAt: string;
};

type BatchInput = { fileName: string; sourcePath: string; file?: { sha256: string }; sourceMissing?: boolean };

function sourcePathKey(filePath: string): string {
  const resolved = path.resolve(filePath);
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved;
}

export function batchItemSourcePath(item: BatchItemState): string {
  return item.originalSourcePath ?? item.sourcePath;
}

export function isBatchSource(item: BatchInput, saved: BatchItemState): boolean {
  return sourcePathKey(item.sourcePath) === sourcePathKey(batchItemSourcePath(saved));
}

export function matchesBatchInput(item: BatchInput, saved: BatchItemState): boolean {
  return isBatchSource(item, saved) && item.file !== undefined && item.file.sha256 === saved.sha256;
}

export function hasBatchResult(item: BatchItemState): boolean {
  return item.status === 'COMPLETED' || item.status === 'SKIPPED';
}

/** 用未完成文件的原路径与内容确认批次身份，再恢复整个批次的清单。 */
export async function findResumableBatch(stateDir: string, items: BatchInput[]): Promise<BatchState | undefined> {
  if (!items.some((item) => item.file)) return undefined;
  let entries: string[];
  try { entries = await readdir(path.join(stateDir, 'batches')); }
  catch (error: unknown) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw error;
  }
  const candidates: BatchState[] = [];
  const currentByPath = new Map(items.map((item) => [sourcePathKey(item.sourcePath), item]));
  for (const name of entries.filter((name) => name.endsWith('.json'))) {
    const state = await readBatchState(stateDir, path.basename(name, '.json'));
    if (!state || state.mode === 'precheck' || state.status === 'COMPLETED') continue;
    // 旧版本没有 mode，纯预检批次没有提交或处理的证据。
    if (!state.mode && !state.items.some((item) => item.batchId || hasBatchResult(item)
      || item.status === 'SUBMITTED' || item.status === 'PROCESSING' || item.status === 'FAILED')) continue;
    const matchedPending = state.items.some((old) => {
      const current = currentByPath.get(sourcePathKey(batchItemSourcePath(old)));
      return !hasBatchResult(old) && current?.file && matchesBatchInput(current, old);
    });
    if (!matchedPending) continue;
    for (const old of state.items) {
      if (hasBatchResult(old)) continue;
      const originalPath = batchItemSourcePath(old);
      const current = currentByPath.get(sourcePathKey(originalPath));
      if (current?.file && old.sha256 && !matchesBatchInput(current, old)) {
        throw new Error(`待报备文件 ${old.fileName} 与原批次 ${state.batchId} 的内容不一致，请核对后再续跑。`);
      }
      if (current?.file) continue;
      // 兼容归档已完成、批次快照尚未来得及落盘就退出的情况。
      const filing = old.sha256 ? await readFilingState(stateDir, old.sha256, originalPath) : undefined;
      if (filing?.status !== 'COMPLETED') continue;
      Object.assign(old, { status: 'COMPLETED', batchId: filing.batchId, total: filing.total,
        succeeded: filing.succeeded, failed: filing.failed, sedpPath: filing.sedpPath,
        downloadPath: filing.downloadPath, failureExportPath: filing.failureExportPath,
        failureExportBatchId: filing.failureExportBatchId, lastError: undefined, updatedAt: filing.updatedAt });
    }
    candidates.push(state);
  }
  if (candidates.length > 1) throw new Error('剩余文件匹配多个未完成批次，请核对运行状态后重试。');
  return candidates[0];
}

export type BatchState = {
  mergedResults?: Record<string, string>;
  version: 1;
  mode?: 'precheck' | 'submit';
  batchId: string;
  createdAt: string;
  updatedAt: string;
  status: BatchStateStatus;
  total: number;
  completed: number;
  failed: number;
  skipped: number;
  items: BatchItemState[];
};

export function buildBatchId(items: Array<{ fileName: string; sha256?: string; sourcePath?: string }>): string {
  const identity = [...items]
    .map((item) => `${item.sha256 ?? ''}:${item.fileName}:${item.sourcePath ?? ''}`)
    .sort()
    .join('|');
  return `batch-${createHash('sha256').update(identity).digest('hex').slice(0, 16)}`;
}

function batchPath(stateDir: string, batchId: string): string {
  return path.join(stateDir, 'batches', `${batchId}.json`);
}

export async function readBatchState(stateDir: string, batchId: string): Promise<BatchState | undefined> {
  try {
    return JSON.parse(await readFile(batchPath(stateDir, batchId), 'utf8')) as BatchState;
  } catch (error: unknown) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return undefined;
    throw error;
  }
}

export async function writeBatchState(stateDir: string, state: BatchState): Promise<void> {
  await mkdir(path.join(stateDir, 'batches'), { recursive: true });
  const destination = batchPath(stateDir, state.batchId);
  const temporary = `${destination}.${process.pid}.tmp`;
  await writeFile(temporary, `${JSON.stringify(state, null, 2)}\n`, 'utf8');
  await rename(temporary, destination);
}

export function summarizeBatch(state: BatchState): BatchState {
  const completed = state.items.filter((item) => item.status === 'COMPLETED').length;
  const failed = state.items.filter((item) => item.status === 'FAILED' || item.status === 'VALIDATION_FAILED').length;
  const skipped = state.items.filter((item) => item.status === 'SKIPPED').length;
  const unfinished = state.items.some((item) => !['COMPLETED', 'FAILED', 'VALIDATION_FAILED', 'SKIPPED'].includes(item.status));
  return {
    ...state,
    updatedAt: new Date().toISOString(),
    completed,
    failed,
    skipped,
    status: unfinished ? 'RUNNING' : failed > 0 ? 'COMPLETED_WITH_ERRORS' : 'COMPLETED',
  };
}
