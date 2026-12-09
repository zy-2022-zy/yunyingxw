import type { Frame, JSHandle, Page } from 'playwright';
import { PortalSessionExpired } from './portal-session.js';

type Component = { $options?: { name?: string } } & Record<string, unknown>;
type PortalRoute = { hash: string; component: string; method: string; label: string };

export async function withPortalComponent<T>(
  page: Page, baseUrl: string, route: PortalRoute,
  perform: (frame: Frame, controller: JSHandle<unknown>) => Promise<T>,
): Promise<T> {
  const dest = new URL(baseUrl);
  dest.hash = route.hash;
  const name = 'changsha-portal-background';
  await page.evaluate(({ name, url, label }) => {
    const frame = document.createElement('iframe');
    frame.name = name;
    frame.title = label;
    frame.setAttribute('sandbox', 'allow-same-origin allow-scripts');
    frame.setAttribute('aria-hidden', 'true');
    frame.tabIndex = -1;
    frame.style.cssText = 'position:fixed;left:-10000px;top:0;width:1440px;height:960px;pointer-events:none';
    frame.src = url;
    document.body.appendChild(frame);
  }, { name, url: dest.href, label: route.label });
  const element = page.locator(`iframe[name="${name}"]`);
  try {
    const frame = await (await element.elementHandle())?.contentFrame();
    if (!frame) throw new Error('无法加载长沙门户的' + route.label + '。');
    const controller = await frame.waitForFunction(({ component, method }) => {
      if (/^#\/login(?:[/?]|$)/.test(location.hash)) return { requiresLogin: true };
      const root = document.getElementById('app') ?? document.body;
      for (const element of [root, ...root.querySelectorAll('*')]) {
        const instance = (element as Element & { __vue__?: Component }).__vue__;
        if (instance?.$options?.name === component && typeof instance[method] === 'function') return instance;
      }
      return null;
    }, { component: route.component, method: route.method }, { polling: 250, timeout: 15_000 })
      .catch(() => { throw new Error('长沙门户的' + route.label + '未就绪，请确认当前账号具有对应权限。'); });
    try {
      if (await controller.evaluate(value => value !== null && 'requiresLogin' in value)) throw new PortalSessionExpired();
      return await perform(frame, controller);
    } catch (error) {
      if (/^#\/login(?:[/?]|$)/.test(new URL(frame.url()).hash)) throw new PortalSessionExpired();
      throw error;
    } finally {
      await controller.dispose();
    }
  } finally {
    await element.evaluate(frame => frame.remove()).catch(() => undefined);
  }
}
