import { readFile } from 'node:fs/promises';
import { defineConfig, mergeConfig, type Plugin } from 'vite';
import appConfig from '../../../vite.config';

const entry = '/e2e/fixtures/time-range/index.html';
const fixture: Plugin = {
  name: 'time-range-fixture',
  configureServer(server) {
    server.middlewares.use(async (request, response, next) => {
      if (request.url?.split('?')[0] !== entry) return next();
      try {
        const html = await server.transformIndexHtml(entry, await readFile(new URL('./index.html', import.meta.url), 'utf8'));
        response.setHeader('Content-Type', 'text/html');
        response.end(html);
      } catch (error) { next(error); }
    });
  },
};
const app = new URL('./app.svelte.ts', import.meta.url).pathname;

export default defineConfig(mergeConfig(appConfig, { plugins: [fixture], resolve: {
  alias: [
    { find: /^\$app\/(state|navigation)$/, replacement: app },
    { find: '$env/dynamic/public', replacement: new URL('../resource-revisions/public-env.ts', import.meta.url).pathname },
  ],
} }));
