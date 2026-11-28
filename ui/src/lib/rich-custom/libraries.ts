/**
 * Platform libraries a custom block may declare. The frame has no network, so the
 * viewer fetches each pinned file from Cognis's own origin, verifies its SRI hash,
 * and passes the code into the frame. Versions come from the lockfile; a dependency
 * update changes the bytes and fails `libraries.test.ts` until the hash is updated.
 */
import chartUrl from '../../../node_modules/chart.js/dist/chart.umd.min.js?url';
import d3Url from '../../../node_modules/d3/dist/d3.min.js?url';

export const CUSTOM_LIBRARIES = {
  // Chart.js 4: canvas charts, exposed as `Chart`. Already the Rich chart renderer.
  chartjs: { url: chartUrl, integrity: 'sha384-Emf5ZVIUiarAdhkgtqK+5/Z5qIvM6QoVrS+qAVtfyZVuD5lIHrac0me485+Antp0' },
  // d3 7: scales, shapes and layouts for bespoke SVG views, exposed as `d3`.
  d3: { url: d3Url, integrity: 'sha384-LxfWGZyh6PaLjBRPf7NWiEYs9Mn0UQ6ZmqbLLZhxlOBBNWF2a2K0Pfc5efkrNnhQ' },
} as const;
export type CustomLibrary = keyof typeof CUSTOM_LIBRARIES;

const loaded = new Map<CustomLibrary, Promise<string>>();

/** Load each declared library once per page, rejecting bytes that do not match the pin. */
export function loadCustomLibrary(name: CustomLibrary): Promise<string> {
  let code = loaded.get(name);
  if (!code) {
    const { url, integrity } = CUSTOM_LIBRARIES[name];
    code = fetch(url, { integrity, credentials: 'omit', referrerPolicy: 'no-referrer' }).then(response => {
      if (!response.ok) throw new Error(`The ${name} library could not be loaded.`);
      return response.text();
    });
    code.catch(() => loaded.delete(name));
    loaded.set(name, code);
  }
  return code;
}
