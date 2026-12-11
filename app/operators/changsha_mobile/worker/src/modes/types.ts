import type { ImportResult, MobilePortal } from '../filing/portal.js';
import type { FilingDriver } from '../filing/runner.js';
import type { Config } from '../reject/config.js';
import type { DateRange } from '../reject/dates.js';
import type { RejectPage, RejectPortal } from '../reject/portal.js';
import type { Portal } from '../reject/runner.js';
import type { Page } from 'playwright';

type ExportInfo = {
  saved?: { exportBatchId?: string };
  requestedId?: string;
  record: (exportBatchId?: string) => Promise<void>;
};

export type PortalMode = {
  filing: (portal: MobilePortal) => FilingDriver;
  readImport: (portal: MobilePortal, id: string) => Promise<ImportResult | undefined>;
  exportFailures: (portal: MobilePortal, result: ImportResult, info: ExportInfo) =>
    Promise<{ exportBatchId?: string; failureExportPath?: string }>;
  readRejects: (portal: RejectPortal, range: DateRange, page?: number) => Promise<RejectPage>;
  launchReject: (config: Config, residentPage?: Page) => Promise<Portal>;
};
