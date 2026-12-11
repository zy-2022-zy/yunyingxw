import type { BrowserContext, Page, Response, Route } from 'playwright';
import { isCompleteXlsx, repairXlsx } from './reject/workbook.js';
import { PortalSessionExpired } from './portal-session.js';

export function nonnegativeInteger(value: unknown): number | undefined {
  const number = typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : value;
  return typeof number === 'number' && Number.isSafeInteger(number) && number >= 0 ? number : undefined;
}

export async function readPortalRows(response: Response) {
  const body = await response.json().catch(() => undefined);
  if (response.status() === 401 || nonnegativeInteger(body?.code) === 401) throw new PortalSessionExpired();
  if (response.status() === 403 || nonnegativeInteger(body?.code) === 403) throw new Error('当前账号没有此项门户查询权限。');
  const total = nonnegativeInteger(body?.total);
  if (body?.code !== 200 || total === undefined || !Array.isArray(body.rows)
    || body.rows.some((row: unknown) => row === null || typeof row !== 'object' || Array.isArray(row))) {
    throw new Error('门户未返回可读取的查询结果，请核对门户或切换到自动化查询。');
  }
  return { total, rows: body.rows as Record<string, unknown>[] };
}

export async function readExportTask(response: Response, taskId: string) {
  const { total, rows } = await readPortalRows(response);
  if (total === 0 && rows.length === 0) return undefined;
  const task = rows[0];
  if (total !== 1 || rows.length !== 1 || task.taskId !== taskId) {
    throw new Error('门户返回的导出任务与指定批次号不一致。');
  }
  return task;
}

export async function readPortalReceipt(
  page: Page,
  portalUrl: string,
  method: 'POST' | 'PUT',
  endpoint: string,
  trigger: () => Promise<void>,
  matches: (response: Response) => boolean = () => true,
): Promise<string> {
  const base = new URL(portalUrl);
  const endpointPath = base.pathname.replace(/\/$/, '') + '/api/portal-api/' + endpoint;
  const [response] = await Promise.all([
    page.waitForResponse(value => {
      const url = new URL(value.url());
      return url.origin === base.origin && url.pathname.replace(/\/$/, '') === endpointPath
        && value.request().method() === method && matches(value);
    }, { timeout: 45_000 }),
    trigger(),
  ]).catch(() => { throw new Error('未取得门户受理回执，请核对门户任务后再操作。'); });
  const result = await response.json().catch(() => undefined);
  if (response.status() === 401 || nonnegativeInteger(result?.code) === 401) throw new PortalSessionExpired();
  if (!response.ok() || nonnegativeInteger(result?.code) !== 200
    || typeof result.msg !== 'string' || !/^\d{12,64}$/.test(result.msg)) {
    throw new Error('门户未返回有效的受理批次号，请核对门户任务后再操作。');
  }
  return result.msg;
}

export async function openReceiptDetails(page: Page): Promise<void> {
  const detail = page.locator('.el-message-box:visible, [role="dialog"]:visible')
    .getByRole('button', { name: '查看详情', exact: true }).last();
  try {
    await detail.waitFor({ state: 'visible', timeout: 3_000 });
    await detail.click({ timeout: 3_000 });
  } catch { /* 门户可能已经完成跳转，批次号以受理回执为准。 */ }
}

export async function readPortalDownload(
  context: BrowserContext,
  portalUrl: string,
  endpoint: 'downloadFile' | 'downloadFileByFileId',
  trigger: () => Promise<void>,
  timeout = 60_000,
): Promise<Buffer> {
  const base = new URL(portalUrl);
  const endpointPath = base.pathname.replace(/\/$/, '') + '/api/file-api/exportFile/' + endpoint;
  const matches = (url: URL) => url.origin === base.origin && url.pathname === endpointPath;
  let receive!: (bytes: Buffer) => void;
  const received = new Promise<Buffer>(resolve => { receive = resolve; });
  const handler = async (route: Route) => {
    const response = await route.fetch({ maxRedirects: 0, maxRetries: 0, timeout }).catch(() => undefined);
    if (!response) {
      await route.abort().catch(() => undefined);
      return;
    }
    try {
      const raw = response.ok() ? await response.body() : undefined;
      const bytes = raw && repairXlsx(raw);
      // 浏览器仍收到门户原响应。工作台保留接口返回的完整文件，避免依赖系统下载事件。
      await route.fulfill({ response, body: raw });
      if (bytes && isCompleteXlsx(bytes)) receive(bytes);
    } catch {
      await route.abort().catch(() => undefined);
    } finally {
      await response.dispose().catch(() => undefined);
    }
  };
  await context.route(matches, handler);
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const expired = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error('门户下载接口未返回完整的 Excel 文件。')), timeout);
    });
    const [, bytes] = await Promise.race([Promise.all([trigger(), received]), expired]);
    return bytes;
  } finally {
    clearTimeout(timer);
    await context.unroute(matches, handler);
  }
}
