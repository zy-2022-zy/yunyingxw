import { createDecipheriv, createHmac, randomBytes } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { chromium, type BrowserContext, type Page, type Request } from 'playwright';

/**
 * 门户网关层签名密钥：来自前端 JS 模块 222a 里 base64 常量
 * cWF6d3N4aGppZm8xMjM0NTY3MA== 的解码值。可用 MOBILE_PORTAL_SIGN_KEY 覆盖，
 * 便于门户前端改版换密钥时不动代码。
 */
const DEFAULT_SIGN_KEY = 'qazwsxhjifo12345670';

export type PortalSignature = {
  authorization: string;
  'sc-nonce': string;
  'sc-timestamp': string;
  'sc-session-sign': string;
};

/**
 * 生成门户网关层签名头。
 *
 * 公式：sc-session-sign = HMAC-SHA256(key, "<Portal-Token>#<nonce>#<timestamp>").hex()
 * 待签消息只含 token / nonce / timestamp，不签 URL、query 或 body，
 * 所以同一函数对门户所有 JSON 接口通用。
 *
 * nonce 为随机 16 字节的 32 位小写 hex，timestamp 为 13 位毫秒时间戳。
 * 二者每次请求都必须现生成 —— 从页面请求里捕获的旧值会因时间戳越界被判 405。
 */
export function buildPortalSignature(
  token: string,
  now: number = Date.now(),
  nonce: string = randomBytes(16).toString('hex'),
  key: string = process.env.MOBILE_PORTAL_SIGN_KEY?.trim() || DEFAULT_SIGN_KEY,
): PortalSignature {
  const timestamp = String(now);
  const sign = createHmac('sha256', key)
    .update(`${token}#${nonce}#${timestamp}`)
    .digest('hex');
  return {
    authorization: `Bearer ${token}`,
    'sc-nonce': nonce,
    'sc-timestamp': timestamp,
    'sc-session-sign': sign,
  };
}

export type PortalSessionState = 'closed' | 'checking' | 'login_required' | 'expired' | 'signed_in';

export type PortalMultipartSpec = {
  /** 表单里承载文件的字段名，门户用 file。 */
  field?: string;
  /** 本地文件绝对路径（由数据网关校验后才传入）。 */
  file_path: string;
  /** 上传给门户的文件名，可用简短名规避门户对长文件名的静默拒绝。 */
  file_name?: string;
  mime_type?: string;
  /** 随文件一起提交的普通表单字段，例如 type / updateIfExist。 */
  form?: Record<string, string | number | boolean | null | undefined>;
};

export type PortalRequestSpec = {
  method: 'GET' | 'POST' | 'PUT' | 'DELETE';
  /** 相对路径，例如 port/real/pageList；也支持 portal-api/...、admin-api/... 或 /api/... */
  path: string;
  params?: Record<string, string | number | boolean | null | undefined>;
  body?: unknown;
  /** multipart 文件上传；存在时忽略 body，字段自动带门户签名头。 */
  multipart?: PortalMultipartSpec;
  headers?: Record<string, string>;
  timeout?: number;
  /** 主动探测专用：跳过 ensure，不跳页面、不等待人工登录。 */
  probe?: boolean;
};

export type PortalHttpResult = {
  status: number;
  ok: boolean;
  url: string;
  data: unknown;
  text?: string;
  /** 确定失效会抛 PortalSessionExpired，疑似信号仅用于诊断。 */
  session_expired?: boolean;
  session_suspected?: boolean;
  session_reason?: string;
};

export type ObservedEndpoint = {
  method: string;
  path: string;
  param_names: string[];
  seen_at: string;
};

export type AuthSnapshot = {
  version: 1;
  saved_at: string;
  origin: string;
  app_base: string;
  api_base: string;
  cookie_names: string[];
  local_storage_keys: string[];
  session_storage_keys: string[];
  header_names: string[];
  observed_endpoints: ObservedEndpoint[];
};

/** 门户对部分响应启用 AES 加密（响应头 sc-encrypt: true）。
 *  key = 本地 yyyyMMdd + SIGN_KEY 前 8 位，iv 固定 0123456789ABEDEF，AES-128-CBC + PKCS7。
 *  仅用于读回明文，不涉及请求体加密。 */
export function decryptPortalResponse(raw: string, key: string, now = new Date()): string {
  const date = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}`;
  const respKey = Buffer.from(date + key.slice(0, 8), 'utf8');
  const decipher = createDecipheriv('aes-128-cbc', respKey, Buffer.from('0123456789ABEDEF', 'utf8'));
  return Buffer.concat([decipher.update(Buffer.from(raw, 'base64')), decipher.final()]).toString('utf8');
}

export class PortalSessionExpired extends Error {
  constructor() {
    super('长沙门户登录已失效，请在工作台打开的门户窗口重新登录。');
  }
}

export type SessionExpiryVerdict = {
  confirmed: boolean;
  suspected: boolean;
  reason: string;
};

const SESSION_HINT_PATTERN = /未登录|登录已失效|登录失效|登录过期|重新登录|请登录|会话已过期|会话失效|登录超时|身份已过期|unauthorized|session[^\n]{0,20}(?:expired|invalid)|not\s+logged\s+in|login\s+again/i;

/**
 * 会话失效的保守判据。
 *
 * 确定失效：HTTP 401 / 业务码 401。
 * 疑似失效：403、非 405 的 5xx、业务码 500、响应含登录失效文案、被重定向到登录页 HTML。
 * 405 是签名层失败（缺头 / sign 错 / 时间戳越界），与会话无关，明确排除，
 * 否则签名配置出错会被误报成「请重新登录」。
 *
 * 403、5xx 和疑似重定向需要与真实的登录失效分开处理。
 */
export function detectSessionExpiry(
  status: number,
  code: number | undefined,
  body: unknown,
  raw: string,
): SessionExpiryVerdict {
  if (status === 401 || code === 401) {
    return { confirmed: true, suspected: true, reason: '门户返回 401（登录已失效）' };
  }
  if (status === 405 || code === 405) {
    return { confirmed: false, suspected: false, reason: '' };
  }
  const text = body && typeof body === 'object'
    ? String((body as Record<string, unknown>).msg ?? (body as Record<string, unknown>).message ?? '')
    : '';
  if (SESSION_HINT_PATTERN.test(text)) {
    return { confirmed: false, suspected: true, reason: `响应含登录失效文案：${text.slice(0, 80)}` };
  }
  if (raw.length < 4000 && /<html/i.test(raw) && /login|登录/i.test(raw)) {
    return { confirmed: false, suspected: true, reason: '响应是登录页 HTML，疑似被重定向' };
  }
  if (status === 403 || code === 403) {
    return { confirmed: false, suspected: true, reason: '门户返回 403（权限或会话异常）' };
  }
  if (status >= 500 || code === 500) {
    return { confirmed: false, suspected: true, reason: `门户返回 ${code ?? status}，接口暂时无法处理请求` };
  }
  return { confirmed: false, suspected: false, reason: '' };
}

/**
 * 门户可能部署在 /ismsports/、/temps/ 等不同路径下。只按 origin 判断，
 * 避免配置里的旧路径与用户实际打开的门户路径不一致时把会话误判成失效。
 */
function isPortalPage(url: string, base: URL): boolean {
  try {
    const parsed = new URL(url);
    if (parsed.origin !== base.origin) return false;
    if (parsed.pathname.startsWith(base.pathname)) return true;
    return /^\/[A-Za-z0-9_-]+\/$/.test(parsed.pathname) || parsed.pathname.includes('/api/');
  } catch {
    return false;
  }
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
  private forceNavigate = false;
  /** 可从实际页面/请求自动修正，故不是 readonly。 */
  private base: URL;
  private apiBase?: string;
  /** 从门户 XHR/fetch 请求里捕获的认证头，用于脱离页面直接调用门户 API。 */
  private authHeaders: Record<string, string> = {};
  /** 门户页面实际调用过的接口清单，供工作台发现数据接口。 */
  private observed = new Map<string, ObservedEndpoint>();

  constructor(
    baseUrl: string,
    private readonly profileDir: string,
    private readonly channel?: 'chrome' | 'msedge',
    private readonly loginTimeout = 600_000,
  ) {
    this.base = new URL(baseUrl);
  }

  /** 登录时可指定门户地址（例如截图里的 /temps/），无需改环境变量或重启服务。 */
  setBase(baseUrl: string): void {
    const parsed = new URL(baseUrl);
    if (parsed.protocol !== 'https:') throw new Error('门户地址必须使用 HTTPS。');
    const appPath = parsed.pathname.endsWith('/') ? parsed.pathname : parsed.pathname + '/';
    this.base = new URL(parsed.origin + appPath);
    this.apiBase = this.apiRoot(appPath);
    // 指定新门户地址时，即使当前页面属于同一 origin，也要切到新应用路径。
    this.forceNavigate = true;
  }

  private apiRoot(appPath: string): string {
    return this.base.origin + (appPath === '/' ? '' : appPath.slice(0, -1)) + '/api/';
  }

  private captureRequest(request: Request): void {
    let url: URL;
    try {
      url = new URL(request.url());
    } catch {
      return;
    }
    if (url.origin !== this.base.origin) return;
    const match = /^(.*?)\/api\/(?:portal-api|admin-api|file-api)\//.exec(url.pathname);
    if (!match) return;

    const prefix = match[1] || '';
    const appPath = prefix.endsWith('/') ? prefix : prefix + '/';
    if (url.origin + appPath !== this.base.href) this.base = new URL(url.origin + appPath);
    this.apiBase = this.apiRoot(appPath);

    const headers = request.headers();
    // 门户把 token 放在 Authorization / 自定义 token 头里，cookie 则由浏览器上下文共享。
    for (const [name, value] of Object.entries(headers)) {
      // sc-* 是每次请求现算的动态签名头，捕获旧值再复用必然被判越界，不能存进静态快照。
      if (/^sc-(?:nonce|timestamp|session-sign|naughty)$/i.test(name)) continue;
      if (/^(authorization|.*token.*|.*auth.*|x-[a-z0-9-]+)$/i.test(name)) {
        this.authHeaders[name.toLowerCase()] = value;
      }
    }
    for (const name of ['accept', 'referer', 'origin', 'user-agent', 'x-requested-with', 'content-type']) {
      if (headers[name]) this.authHeaders[name] = headers[name];
    }

    const key = `${request.method()} ${url.pathname}`;
    if (!this.observed.has(key)) {
      this.observed.set(key, {
        method: request.method(), path: url.pathname,
        param_names: [...url.searchParams.keys()], seen_at: new Date().toISOString(),
      });
      if (this.observed.size > 200) {
        const oldest = this.observed.keys().next().value;
        if (oldest) this.observed.delete(oldest);
      }
    }
  }

  private async getPage(): Promise<Page> {
    if (this.page && !this.page.isClosed()) return this.page;
    if (!this.context) {
      const context = await chromium.launchPersistentContext(this.profileDir, {
        channel: this.channel, headless: false, acceptDownloads: true, viewport: { width: 1440, height: 960 },
        args: ['--disable-gpu'],
      });
      this.context = context;
      context.on('request', request => this.captureRequest(request));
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
        && url.pathname === this.base.pathname + 'api/admin-api/admin/user/getInfo') this.expired = true;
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

  async ensure(onWaiting: (expired: boolean) => Promise<void>, showWindow = false, failFast = false): Promise<Page> {
    const page = await this.getPage();
    // 数据类请求不做「等人来登录」：已判定失效就立刻抛，由工作台提示重新登录，
    // 避免一个查询接口卡在登录等待里最长 10 分钟。
    if (failFast && this.expired) throw new PortalSessionExpired();
    const expired = this.expired || (this.wasSignedIn && isLoginPage(page.url(), this.base));
    if (this.forceNavigate || !isPortalPage(page.url(), this.base)
        || (expired && !isLoginPage(page.url(), this.base))) {
      const destination = new URL(this.base);
      destination.hash = expired ? '/login?redirect=%2Findex' : '/index';
      await page.goto(destination.href, { waitUntil: 'domcontentloaded', timeout: 30_000 });
      this.forceNavigate = false;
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

  /** 当前会话的 Portal-Token：优先取浏览器 cookie jar，页面捕获的 authorization 兜底。 */
  private async currentToken(): Promise<string> {
    try {
      const cookies = this.context ? await this.context.cookies() : [];
      const found = cookies.find(cookie => cookie.name === 'Portal-Token' && cookie.value);
      if (found) return found.value;
    } catch {
      // cookie jar 暂时不可读时，退回页面请求头里捕获到的值。
    }
    return (this.authHeaders['authorization'] ?? '').replace(/^Bearer\s+/i, '').trim();
  }

  /**
   * 用浏览器上下文的 cookie jar + 实时生成的网关签名头，直接请求门户 JSON 接口。
   * 请求不再经过页面 UI 或 Vue 组件，工作台因此可以同步返回数据。
   *
   * 注意：门户网关层要求 sc-nonce / sc-timestamp / sc-session-sign 三头，
   * 且 Authorization 必须存在。这些头每次请求现算，不能复用页面捕获的旧值。
   * 签名对 GET / POST 同样生效；门户前端对部分请求设了 encrypted 开关，
   * 只有标记为加密的提交类请求（登录、报备、导入）另有 AES+RSA 请求体加密，
   * 本方法不实现那层（这些流程仍走原有接口模式）。明文 POST 查询实测可用。
   */
  async portalRequest(spec: PortalRequestSpec, saveWorkbook?: (body: Buffer) => Promise<boolean>): Promise<PortalHttpResult> {
    // probe 只发一个只读请求，不跳页面、不等人工登录；普通请求走 failFast ensure。
    if (!spec.probe) await this.ensure(async () => {}, false, true);
    const context = this.context;
    if (!context) throw new Error('门户浏览器上下文未就绪。');
    const token = await this.currentToken();
    if (!token) throw new Error('未获取到 Portal-Token，请先在门户窗口完成登录。');
    const url = this.resolveApiUrl(spec.path, spec.params ?? {});
    // 签名三头放在最后合并，避免被调用方传入的 headers 覆盖导致 405。
    const signature = buildPortalSignature(token);
    const headers: Record<string, string> = {
      ...this.authHeaders, ...(spec.headers ?? {}), ...signature,
    };
    for (const key of ['host', 'content-length', 'cookie', 'accept-encoding', 'connection']) delete headers[key];

    let data: string | undefined;
    let multipart: Record<string, string | number | boolean | { name: string; mimeType: string; buffer: Buffer }> | undefined;
    if (spec.multipart) {
      const file = await readFile(spec.multipart.file_path);
      const name = spec.multipart.file_name || path.basename(spec.multipart.file_path);
      multipart = {};
      for (const [key, value] of Object.entries(spec.multipart.form ?? {})) {
        if (value !== null && value !== undefined) multipart[key] = String(value);
      }
      multipart[spec.multipart.field || 'file'] = {
        name,
        mimeType: spec.multipart.mime_type || 'application/octet-stream',
        buffer: file,
      };
      // multipart 的 Content-Type 由 Playwright 自动生成（含 boundary），不能手工指定。
      delete headers['content-type'];
    } else if (spec.body !== undefined && spec.body !== null) {
      data = typeof spec.body === 'string' ? spec.body : JSON.stringify(spec.body);
      const current = headers['content-type'] ?? '';
      headers['content-type'] = current && !/x-www-form-urlencoded/i.test(current)
        ? current : 'application/json;charset=UTF-8';
    }
    const response = await context.request.fetch(url.href, {
      method: spec.method, headers, ...(multipart ? { multipart } : { data }),
      timeout: Math.max(1, spec.timeout ?? 30) * 1000,
    });
    const status = response.status();
    if (saveWorkbook && response.ok() && await saveWorkbook(await response.body())) {
      await response.dispose();
      return { status, ok: true, url: url.href, data: null };
    }
    let raw = await response.text();
    if (String(response.headers()['sc-encrypt'] ?? '').toLowerCase() === 'true') {
      const signKey = process.env.MOBILE_PORTAL_SIGN_KEY?.trim() || DEFAULT_SIGN_KEY;
      try {
        raw = decryptPortalResponse(raw, signKey);
      } catch {
        return { status, ok: false, url: url.href, data: null,
          text: `响应已加密但解密失败（可能跨日或密钥变更）：${raw.slice(0, 300)}` };
      }
    }
    let body: unknown;
    try {
      body = JSON.parse(raw);
    } catch {
      body = undefined;
    }
    const code = body && typeof body === 'object' && 'code' in body
      ? Number((body as { code?: unknown }).code) : undefined;
    const verdict = detectSessionExpiry(status, code, body, raw);
    if (verdict.confirmed) {
      if (saveWorkbook) {
        const check = await this.probeSession();
        if (check.state !== 'expired') {
          return { status, ok: false, url: url.href, data: body ?? null, session_reason: '门户拒绝了本次文件下载' };
        }
      }
      this.expired = true;
      throw new PortalSessionExpired();
    }
    // 门户用 HTTP 200 包裹业务错误码（405 签名失败 / 500 内部错误），
    // 不能只看 HTTP 状态，否则会把失败当成功返回给调用方。
    const bizOk = code === undefined || code === 200 || code === 0;
    return {
      status, ok: response.ok() && status < 400 && bizOk, url: url.href,
      data: body ?? null, ...(body === undefined ? { text: raw.slice(0, 8000) } : {}),
      ...(verdict.suspected ? { session_suspected: true, session_reason: verdict.reason } : {}),
    };
  }

  private resolveApiUrl(target: string, params: Record<string, string | number | boolean | null | undefined>): URL {
    if (target.includes('://') || target.startsWith('//') || target.includes('..')) {
      throw new Error('接口路径必须为门户内的相对路径。');
    }
    const appPath = this.base.pathname;
    const root = appPath === '/' ? '' : appPath.slice(0, -1);
    const apiBase = this.apiBase ?? this.base.origin + root + '/api/';
    let href: string;
    if (target.startsWith('/api/')) href = this.base.origin + root + target;
    else if (/^(?:portal-api|admin-api|file-api)\//.test(target)) href = apiBase + target;
    else if (target.startsWith('/')) href = apiBase + 'portal-api' + target;
    else href = apiBase + 'portal-api/' + target;
    const encoded = Object.entries(params)
      .filter(([, value]) => value !== null && value !== undefined)
      .map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`)
      .join('&');
    // 用 %20 而不是 + 表示空格，与门户自身请求（及生产抓包记录）保持一致。
    const url = new URL(encoded ? href + (href.includes('?') ? '&' : '?') + encoded : href);
    return url;
  }

  /** 把门户页面切到指定 hash 路由，借页面自身的请求发现真实接口路径。 */
  async observe(hash: string): Promise<ObservedEndpoint[]> {
    const page = await this.ensure(async () => {}, false, true);
    if (hash) {
      await page.evaluate(value => { window.location.hash = value; },
        hash.startsWith('#') ? hash : '#' + hash).catch(() => undefined);
      await page.waitForTimeout(3500);
    }
    return [...this.observed.values()];
  }

  /** 落盘认证快照（仅名称/键名，不写入 cookie 或 token 的值）。 */
  async saveAuthSnapshot(directory: string): Promise<AuthSnapshot> {
    const storage = this.context ? await this.context.storageState() : { cookies: [], origins: [] };
    let localKeys: string[] = [];
    let sessionKeys: string[] = [];
    const page = this.page;
    if (page && !page.isClosed() && page.url().startsWith(this.base.origin)) {
      const keys = await page.evaluate(() => ({
        local: Object.keys(window.localStorage), session: Object.keys(window.sessionStorage),
      })).catch(() => ({ local: [] as string[], session: [] as string[] }));
      localKeys = keys.local;
      sessionKeys = keys.session;
    }
    const snapshot: AuthSnapshot = {
      version: 1, saved_at: new Date().toISOString(),
      origin: this.base.origin, app_base: this.base.href, api_base: this.apiBase ?? '',
      cookie_names: storage.cookies.map(cookie => cookie.name),
      local_storage_keys: localKeys, session_storage_keys: sessionKeys,
      header_names: Object.keys(this.authHeaders),
      observed_endpoints: [...this.observed.values()],
    };
    await mkdir(directory, { recursive: true });
    await writeFile(path.join(directory, 'portal-auth.json'), JSON.stringify(snapshot, null, 2), { mode: 0o600 });
    return snapshot;
  }

  /**
   * 轻量主动探测：打一个只读的 getInfo 接口，不经过页面 UI、不等待人工登录。
   * 页面 DOM 常驻不刷新时 status() 会一直显示已登录，只有主动发请求才能发现
   * 服务端明确拒绝会话时才标记为失效。
   */
  async probeSession(): Promise<{ state: 'signed_in' | 'expired' | 'suspect' | 'unknown'; reason?: string }> {
    if (!this.context || !this.wasSignedIn) return { state: 'unknown' };
    try {
      const result = await this.portalRequest({
        method: 'GET', path: 'admin-api/admin/user/getInfo', params: {}, timeout: 8, probe: true,
      });
      if (result.session_suspected) {
        return { state: 'suspect', reason: result.session_reason };
      }
      if (result.ok) {
        return { state: 'signed_in' };
      }
      return { state: 'suspect',
        reason: result.session_reason || `探测接口返回 HTTP ${result.status}` };
    } catch (error) {
      if (error instanceof PortalSessionExpired) {
        return { state: 'expired', reason: '门户返回 401（登录已失效）' };
      }
      return { state: 'suspect',
        reason: error instanceof Error ? error.message : String(error) };
    }
  }

  loginNeeded(error?: unknown): boolean {
    if (error instanceof PortalSessionExpired) this.expired = true;
    return this.expired || Boolean(this.page && !this.page.isClosed() && isLoginPage(this.page.url(), this.base));
  }

  async close(): Promise<void> {
    await this.context?.close();
  }
}
