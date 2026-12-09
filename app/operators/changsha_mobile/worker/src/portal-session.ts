import { chromium, type BrowserContext, type Page } from 'playwright';

export type PortalSessionState = 'closed' | 'checking' | 'login_required' | 'expired' | 'signed_in';

export class PortalSessionExpired extends Error {
  constructor() {
    super('长沙门户登录已失效，请在工作台打开的门户窗口重新登录。');
  }
}

function isPortalPage(url: string, base: URL): boolean {
  const parsed = new URL(url);
  return parsed.origin === base.origin && parsed.pathname.startsWith(base.pathname);
}

function isLoginPage(url: string, base: URL): boolean {
  return isPortalPage(url, base) && /^#\/login(?:[/?]|$)/.test(new URL(url).hash);
}

export async function isPortalSignedIn(page: Page, baseUrl: string): Promise<boolean> {
  const base = new URL(baseUrl);
  if (page.isClosed() || !isPortalPage(page.url(), base) || isLoginPage(page.url(), base)) return false;
  const shell = page.locator('#breadcrumb-container, .el-menu').first();
  const logout = page.getByText('退出登录', { exact: true }).first();
  return await shell.or(logout).first().count().then(Boolean, () => false);
}

export class ApiPortalSession {
  private context?: BrowserContext;
  private page?: Page;
  private expired = false;
  private wasSignedIn = false;
  private readonly base: URL;

  constructor(
    baseUrl: string,
    private readonly profileDir: string,
    private readonly channel?: 'chrome' | 'msedge',
    private readonly loginTimeout = 600_000,
  ) {
    this.base = new URL(baseUrl);
  }

  private async getPage(): Promise<Page> {
    if (this.page && !this.page.isClosed()) return this.page;
    if (!this.context) {
      const context = await chromium.launchPersistentContext(this.profileDir, {
        channel: this.channel, headless: false, acceptDownloads: true, viewport: { width: 1440, height: 960 },
        args: ['--disable-gpu'],
      });
      this.context = context;
      context.once('close', () => {
        this.context = undefined;
        this.page = undefined;
        this.expired = false;
        this.wasSignedIn = false;
      });
    }
    const page = this.context.pages()[0] ?? await this.context.newPage();
    this.page = page;
    let lastWasLogin = isLoginPage(page.url(), this.base);
    page.on('framenavigated', frame => {
      if (frame !== page.mainFrame()) return;
      const nowLogin = isLoginPage(frame.url(), this.base);
      if (lastWasLogin && !nowLogin && isPortalPage(frame.url(), this.base)) this.expired = false;
      lastWasLogin = nowLogin;
    });
    page.on('response', response => {
      const url = new URL(response.url());
      if (response.status() === 401 && !isLoginPage(page.url(), this.base) && url.origin === this.base.origin
        && url.pathname.startsWith(this.base.pathname + 'api/')) this.expired = true;
    });
    return page;
  }

  async status(): Promise<PortalSessionState> {
    const page = this.page;
    if (!page || page.isClosed()) return 'closed';
    if (this.expired) return 'expired';
    const url = page.url();
    if (isLoginPage(url, this.base)) return this.wasSignedIn ? 'expired' : 'login_required';
    const signedIn = await isPortalSignedIn(page, this.base.href);
    if (this.page !== page || page.isClosed()) return 'closed';
    if (this.expired) return 'expired';
    if (!signedIn || page.url() !== url) return 'checking';
    this.wasSignedIn = true;
    return 'signed_in';
  }

  async ensure(onWaiting: (expired: boolean) => Promise<void>, showWindow = false): Promise<Page> {
    const page = await this.getPage();
    const expired = this.expired || (this.wasSignedIn && isLoginPage(page.url(), this.base));
    if (!isPortalPage(page.url(), this.base) || (expired && !isLoginPage(page.url(), this.base))) {
      const destination = new URL(this.base);
      destination.hash = expired ? '/login?redirect=%2Findex' : '/index';
      await page.goto(destination.href, { waitUntil: 'domcontentloaded', timeout: 30_000 });
    }
    if (showWindow) await page.bringToFront();
    const started = Date.now();
    let toldUser = false;
    let loginShown = isLoginPage(page.url(), this.base);
    do {
      if (page.isClosed()) throw new Error('长沙门户窗口已关闭，请重新打开门户后再查询。');
      loginShown ||= isLoginPage(page.url(), this.base);
      if ((!expired || loginShown) && await isPortalSignedIn(page, this.base.href)) {
        this.expired = false;
        this.wasSignedIn = true;
        return page;
      }
      if (!toldUser && (loginShown || Date.now() - started >= 3_000)) {
        await onWaiting(expired);
        await page.bringToFront();
        toldUser = true;
      }
      await page.waitForTimeout(400);
    } while (Date.now() - started < this.loginTimeout);
    throw new Error('等待长沙门户登录超时。窗口已保留，完成登录后可重新查询。');
  }

  loginNeeded(error?: unknown): boolean {
    if (error instanceof PortalSessionExpired) this.expired = true;
    return this.expired || Boolean(this.page && !this.page.isClosed() && isLoginPage(this.page.url(), this.base));
  }

  async close(): Promise<void> {
    await this.context?.close();
  }
}
