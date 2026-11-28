import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { CUSTOM_LIBRARIES } from './libraries';

const files = {
  chartjs: '../../../node_modules/chart.js/dist/chart.umd.min.js',
  d3: '../../../node_modules/d3/dist/d3.min.js',
} as const;

describe('custom block libraries', () => {
  it('pins the integrity of the exact files the platform serves', () => {
    for (const [name, path] of Object.entries(files)) {
      const bytes = readFileSync(fileURLToPath(new URL(path, import.meta.url)));
      const integrity = `sha384-${createHash('sha384').update(bytes).digest('base64')}`;
      expect(CUSTOM_LIBRARIES[name as keyof typeof CUSTOM_LIBRARIES].integrity, name).toBe(integrity);
    }
  });

  it('offers exactly the names the payload validator accepts', () => {
    // cognis/models/rich_custom.py CUSTOM_LIBRARIES
    expect(Object.keys(CUSTOM_LIBRARIES).sort()).toEqual(['chartjs', 'd3']);
  });
});
