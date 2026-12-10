import type { Frame, Page } from 'playwright';
import { nonnegativeInteger, readPortalReceipt, readPortalRows } from '../portal-response.js';
import { withPortalComponent } from '../portal-frame.js';
import type { DateRange } from './dates.js';

export const realPortListPath = '/port/real/pageList';
export const realPortExportPath = 'port/master/submitExportTask';
const groupRejectStatus = '31';

type QueryController = {
  $options?: { name?: string };
  activeName: string;
  pageNums: { second: number };
  queryRealParams: { dateRange: string[]; portType: string; portStatus: string; createTimeStart: string; createTimeEnd: string };
  checkDateRange: () => void;
  queryRealPortPageList: () => void;
  handleExport: () => void;
};

export function matchesRejectFilters(url: URL, range: DateRange): boolean {
  const params = url.searchParams;
  return url.pathname.endsWith(realPortListPath) && params.get('portType') === '2'
    && params.get('portStatus') === groupRejectStatus
    && params.get('createTimeStart') === range.start + ' 00:00:00'
    && params.get('createTimeEnd') === range.end + ' 23:59:59';
}

async function withRealPortController<T>(
  page: Page, baseUrl: string, range: DateRange,
  perform: (frame: Frame, trigger: (pageNumber: number, exportFile?: boolean) => Promise<void>) => Promise<T>,
): Promise<T> {
  if (range.start.slice(0, 7) !== range.end.slice(0, 7)) {
    throw new Error('长沙门户的真实端口查询不支持跨月，请选择同一月份内的日期。');
  }
  return withPortalComponent(page, baseUrl, {
    hash: '/portReport/portinfo', component: 'Portinfo', method: 'queryRealPortPageList', label: '真实端口数据管理',
  }, (frame, controller) => perform(frame, (pageNumber, exportFile) => controller.evaluate((value, { range, pageNumber, exportFile, portStatus }) => {
    const component = value as QueryController;
    component.activeName = 'second';
    component.pageNums.second = pageNumber;
    component.queryRealParams.dateRange = [range.start, range.end];
    component.queryRealParams.portType = '2';
    component.queryRealParams.portStatus = portStatus;
    component.checkDateRange();
    if (component.queryRealParams.createTimeStart !== range.start + ' 00:00:00'
      || component.queryRealParams.createTimeEnd !== range.end + ' 23:59:59') {
      throw new Error('门户没有应用指定的创建时间，已停止提交。');
    }
    if (exportFile) component.handleExport();
    else component.queryRealPortPageList();
  }, { range, pageNumber, exportFile, portStatus: groupRejectStatus })));
}

export async function collectRejectRows<T>(firstPage: T[], readPage: (pageNumber: number) => Promise<T[]>): Promise<T[]> {
  const rows: T[] = [];
  const seenPages = new Set<string>();
  let entries = firstPage;
  for (let pageNumber = 2; entries.length; pageNumber++) {
    const signature = JSON.stringify(entries);
    if (seenPages.has(signature)) throw new Error('门户重复返回同一页，未能取回全部集团驳回记录。');
    seenPages.add(signature);
    rows.push(...entries);
    entries = await readPage(pageNumber);
  }
  return rows;
}

export async function queryPortalRejects(page: Page, baseUrl: string, range: DateRange, requestedPage?: number) {
  const origin = new URL(baseUrl).origin;
  return withRealPortController(page, baseUrl, range, async (frame, trigger) => {
    async function readPage(pageNumber: number) {
      const [response] = await Promise.all([
        page.waitForResponse(response => {
          const url = new URL(response.url());
          const request = response.request();
          return url.origin === origin && request.method() === 'GET' && request.frame() === frame
            && url.searchParams.get('pageNum') === String(pageNumber) && matchesRejectFilters(url, range);
        }, { timeout: 20_000 }),
        trigger(pageNumber),
      ]);
      const result = await readPortalRows(response);
      const pageSize = nonnegativeInteger(new URL(response.url()).searchParams.get('pageSize'));
      if (!pageSize) throw new Error('无法识别门户响应的分页大小。');
      return { ...result, pageSize };
    }
    const first = await readPage(requestedPage ?? 1);
    if (requestedPage) return first;
    const rows = await collectRejectRows(first.rows, async pageNumber => (await readPage(pageNumber)).rows);
    return { ...first, rows };
  });
}

export function createPortalRejectExport(page: Page, baseUrl: string, range: DateRange): Promise<string> {
  return withRealPortController(page, baseUrl, range, (frame, trigger) => readPortalReceipt(
    page, baseUrl, 'POST', realPortExportPath, async () => {
      await trigger(1, true);
      const dialog = frame.locator('.el-message-box:visible').filter({ hasText: /确定要执行.*批量导出/ });
      // iframe 在屏幕外，使用门户已显示的确认按钮。
      await dialog.getByRole('button', { name: /^确\s*定$/ }).evaluate((button: HTMLElement) => button.click());
    }, response => response.request().frame() === frame,
  ));
}
