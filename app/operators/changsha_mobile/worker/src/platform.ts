import { copyFile, mkdir, readFile, rename, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { prepareBatchFiles, runBatch } from './filing/batch.js';
import { loadConfig as filingConfig } from './filing/config.js';
import { ensureFilingDirectories } from './filing/directories.js';
import { MobilePortal } from './filing/portal.js';
import { recoverArchives } from './filing/recovery.js';
import { acquireRunLock } from './filing/run-lock.js';
import { waitForManualLogin } from './filing/runner.js';
import { loadConfig as rejectConfig } from './reject/config.js';
import { dateRange } from './reject/dates.js';
import { run as runReject } from './reject/runner.js';

type Job = {
  kind: 'precheck' | 'filing' | 'reject';
  input_id?: string;
  files?: { name: string; sha256: string }[];
  start?: string;
  end?: string;
  batch_id?: string;
  results_only?: boolean;
};

const [root, jobDir, browser] = process.argv.slice(2);
const resultPath = path.join(jobDir, 'result.json');

async function writeJson(file: string, value: unknown): Promise<void> {
  const temp = `${file}.${process.pid}.tmp`;
  await writeFile(temp, JSON.stringify(value), { mode: 0o600 });
  await rename(temp, file);
}

function progress(message: string, batchId?: string) {
  return writeJson(path.join(jobDir, 'progress.json'), { message, batchId });
}

async function filing(job: Job) {
  await progress('正在校验 Excel，超限文件将自动拆分。');
  const official = job.kind === 'filing';
  const filingRoot = path.join(root, 'filing');
  const config = filingConfig({
    BROWSER_CHANNEL: browser,
    FILING_ROOT_DIR: filingRoot,
    STATE_DIR: path.join(filingRoot, 'state'),
    DOWNLOAD_DIR: path.join(filingRoot, 'downloads'),
  });
  const artifacts: { label: string; path: string }[] = [];
  const sources: string[] = [];
  if (official) {
    await ensureFilingDirectories(config);
    await recoverArchives(config.stateDir);
  }
  for (const file of job.files ?? []) {
    const input = path.join(root, 'jobs', job.input_id!, 'input', file.name);
    if (!official) {
      sources.push(input);
      continue;
    }
    // A repeat upload of the same name and content reuses the original portal state.
    const pending = path.join(config.pendingDir, file.sha256, file.name);
    await mkdir(path.dirname(pending), { recursive: true });
    const temporary = `${pending}.tmp`;
    await copyFile(input, temporary);
    await rename(temporary, pending);
    sources.push(pending);
  }
  const items = await prepareBatchFiles(sources, official ? {} : { outputRoot: path.join(jobDir, 'splits') }, path.join(jobDir, 'errors'));
  const externalChecks = [...new Set(items.flatMap(item => item.file?.externalChecks ?? []))];
  const valid = items.filter(item => item.file);
  if (!official || !valid.length) {
    return {
      status: valid.length === items.length ? 'completed' : 'partial',
      total: items.length, passed: valid.length, failed: items.length - valid.length, externalChecks,
      rows: items.map(item => {
        if (item.reportPath) artifacts.push({ label: `${item.fileName} 校验错误明细`, path: item.reportPath });
        if (!official && item.splitPart && item.file) artifacts.push({ label: item.fileName, path: item.sourcePath });
        return { name: item.fileName, status: item.error ? 'VALIDATION_FAILED' : 'PRECHECKED',
          count: item.file?.dataRows, error: item.error };
      }),
      artifacts,
    };
  }

  await progress('正在打开门户。若出现登录页，请在浏览器中完成验证码和短信登录。');
  const portal = await MobilePortal.launch(config);
  try {
    await waitForManualLogin(portal);
    await progress('正在提交已通过校验的文件或恢复已有批次。');
    const state = await runBatch({
      config, portal, items, submit: true, force: false,
      onPolling: () => progress('正在轮询门户批次、下载失败明细并生成 SEDP 结果。'),
    });
    const pending = state.status === 'RUNNING';
    for (const [source, output] of Object.entries(state.mergedResults ?? {})) {
      artifacts.push({ label: `${path.basename(source)} 合并 SEDP 结果`, path: output });
    }
    return {
      status: pending ? 'pending' : state.failed || state.items.some(item => item.failed) ? 'partial' : 'completed',
      batchId: state.batchId, total: state.total, completed: state.completed, failed: state.failed, skipped: state.skipped, externalChecks,
      rows: state.items.map(item => {
        if (item.reportPath) artifacts.push({ label: `${item.fileName} 校验错误明细`, path: item.reportPath });
        const resultFile = item.sedpPath ? artifacts.length : undefined;
        if (item.sedpPath) artifacts.push({ label: `${item.fileName} SEDP 结果`, path: item.sedpPath });
        return { name: item.fileName, status: item.status, batchId: item.batchId, count: item.total ?? item.dataRows,
          succeeded: item.succeeded ?? (item.total != null && item.failed != null ? item.total - item.failed : undefined),
          failed: item.failed, error: item.lastError, resultFile };
      }),
      artifacts,
    };
  } finally {
    await portal.close();
  }
}

async function reject(job: Job) {
  const config = rejectConfig({
    BROWSER_CHANNEL: browser,
    AUTH_DIR: path.join(root, 'reject', 'session'),
    STATE_DIR: path.join(root, 'reject', 'state'),
    DOWNLOAD_DIR: path.join(root, 'reject', 'downloads'),
  });
  let batchId = job.batch_id;
  try {
    const state = await runReject(config, {
      range: job.start ? dateRange({ start: job.start, end: job.end }) : undefined,
      batchId, resultsOnly: job.results_only,
      onProgress: async (phase, knownBatchId) => {
        batchId = knownBatchId ?? batchId;
        await progress({
          login: '正在打开门户。若出现登录页，请在浏览器中完成验证码和短信登录。',
          filter: '正在按驳回时间筛选，并创建集团驳回导出任务。',
          download: '正在等待门户导出、合并 Excel 分片并生成 SEDP 文件。',
        }[phase], batchId);
      },
    });
    const artifacts = [{ label: '集团驳回明细 Excel', path: state.downloadPath }];
    if (state.sedpPath) artifacts.push({ label: 'SEDP 上传文件', path: state.sedpPath });
    return {
      status: state.sedpError ? 'partial' : 'completed', batchId: state.batchId, range: state.range,
      summary: state.summary, error: state.sedpError, artifacts,
    };
  } catch (error) {
    return { status: 'failed', batchId, error: error instanceof Error ? error.message : String(error) };
  }
}

async function main() {
  const job = JSON.parse(await readFile(path.join(jobDir, 'request.json'), 'utf8')) as Job;
  const unlock = await acquireRunLock(path.join(root, 'worker'));
  try {
    await writeJson(resultPath, job.kind === 'reject' ? await reject(job) : await filing(job));
  } finally {
    await unlock();
  }
}

main().catch(async error => {
  await writeJson(resultPath, { status: 'failed', error: error instanceof Error ? error.message : String(error) });
  process.exitCode = 1;
});
