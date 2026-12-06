import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { request } from '$lib/feedback/transport';
import RichDeliverable from './RichDeliverable.svelte';

vi.mock('$lib/feedback/transport', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/feedback/transport')>(),
  request: vi.fn(async () => ({ items: [], can_act: false, can_inspect: false })),
}));

const id = 'dlv_' + 'e'.repeat(32);
const posted: Record<string, unknown>[] = [];
const actions = {
  edit_purchase: {
    label: 'Upravit nákup',
    inputs: {
      kava: { type: 'text', max_length: 80, required: true, label: 'Káva' },
      gramy: { type: 'number', min: 0, max: 5000, label: 'Gramy' },
      cena_kc: { type: 'number', min: 0, max: 5000, required: false, label: 'Cena (Kč)' },
      zdroj: { type: 'enum', options: ['manual', 'import'], default: 'import', label: 'Zdroj' },
      metody: { type: 'enum', multiple: true, options: ['espresso', 'filtr'], default: ['filtr'], label: 'Metody' },
    },
    workflow: 'wf_edit',
  },
  rate: { label: 'Rate purchase', inputs: { purchase: { type: 'text', max_length: 40 } }, workflow: 'wf_rate' },
};
const rows = [
  { id: 'p1', bag: 'Kenya', grams: '250', price: null, source: 'manual' },
  { id: 'p2', bag: 'Brazil', grams: 1000, price: 420, source: 'import' },
];

function renderTable(type: 'data_table' | 'table') {
  render(RichDeliverable, { props: {
    instanceId: id, surface: 'standalone',
    payload: {
      title: 'Nákupy', actions,
      blocks: [{
        type, row_key: 'id', rows,
        columns: [{ key: 'id', label: 'Nákup' }, { key: 'bag', label: 'Káva' }, { key: 'grams', label: 'Gramy' }],
        row_action: { run: 'rate', input: 'purchase' },
        row_actions: [{
          run: 'edit_purchase', label: 'Upravit', icon: 'pencil',
          inputs: { kava: 'bag', gramy: 'grams', cena_kc: 'price', zdroj: 'source', metody: 'source' },
          when: { column: 'source', equals: 'manual' },
        }],
      }],
    },
  } });
}

class Events {
  readyState = 1;
  addEventListener() {}
  close() { this.readyState = 2; }
}

beforeEach(() => {
  posted.length = 0;
  vi.stubGlobal('EventSource', Events);
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    deliverable_id: id, source_vector: {}, params: {}, options: {}, invalid_params: [], blocks: {},
    evaluated_at: '2026-11-17T00:00:00Z', evaluator_version: 'rich-data-1',
  })));
  vi.mocked(request).mockImplementation(async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      posted.push(JSON.parse(String(init.body)));
      return {
        run_id: 'run_1', deliverable_id: id, action: 'edit_purchase', triggered_by: 'user:owner@test.invalid',
        surface: 'owner', guest_label: null, status: 'queued', outcome_summary: null, error: null,
        task_id: null, submission_id: null, created_at: '2026-11-17T00:00:00Z', completed_at: null,
        conversation_id: null, share_id: null, inputs: {}, params: {}, steps: [], owner_attention: null,
      } as never;
    }
    return { items: [], can_act: true, can_inspect: true } as never;
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.mocked(request).mockReset();
  vi.mocked(request).mockImplementation(async () => ({ items: [], can_act: false, can_inspect: false }) as never);
});

describe('Rich table row actions', () => {
  beforeAll(async () => {
    await Promise.all([
      import('./ActionControl.svelte'), import('./blocks/DataTableBlock.svelte'), import('./RowActionsCell.svelte'),
      import('lucide-svelte/icons/pencil'),
    ]);
  });

  it.each(['data_table', 'table'] as const)('shows the edit icon only on eligible %s rows next to the keyed action', async (type) => {
    renderTable(type);
    expect(await screen.findByLabelText('Upravit · p1', { selector: 'summary' })).toBeVisible();
    expect(screen.queryByLabelText('Upravit · p2', { selector: 'summary' })).toBeNull();
    // The keyed action has no other inputs, so it stays a direct run button on every row.
    expect(screen.getAllByRole('button', { name: /Rate purchase/ })).toHaveLength(2);
  });

  it('opens the action form prefilled from mapped columns and submits the edited values', async () => {
    renderTable('data_table');
    await fireEvent.click(await screen.findByLabelText('Upravit · p1', { selector: 'summary' }));
    const form = await screen.findByRole('dialog', { name: 'Upravit · p1' });

    // A numeric string cell fills a number input; an empty cell leaves the optional price empty.
    expect(await within(form).findByLabelText('Káva')).toHaveValue('Kenya');
    expect(within(form).getByLabelText('Gramy')).toHaveValue(250);
    expect(within(form).getByLabelText('Cena (Kč)')).toHaveValue(null);

    await fireEvent.input(within(form).getByLabelText('Gramy'), { target: { value: '230' } });
    const submit = within(form).getByRole('button', { name: 'Upravit nákup' });
    await waitFor(() => expect(submit).toBeEnabled());
    await fireEvent.click(submit);

    await waitFor(() => expect(posted).toHaveLength(1), { timeout: 3000 });
    // 'manual' is an offered single choice, but not a valid multiple selection: that keeps its default.
    expect(posted[0].inputs).toEqual({ kava: 'Kenya', gramy: 230, cena_kc: null, zdroj: 'manual', metody: ['filtr'] });
  });
});

describe('Rich image crop input', () => {
  const photo = `art_${'a'.repeat(32)}`;
  const cropActions = {
    crop_photo: {
      label: 'Nastavit výřez',
      inputs: {
        media: { type: 'text', max_length: 40, required: true, label: 'Médium' },
        crop: { type: 'image_crop', label: 'Výřez' },
      },
      workflow: 'wf_crop',
    },
  };
  let loads: HTMLImageElement[] = [];
  beforeAll(async () => {
    await Promise.all([
      import('./ActionControl.svelte'), import('./ImageCropEditor.svelte'), import('./blocks/DataTableBlock.svelte'),
      import('./RowActionsCell.svelte'), import('lucide-svelte/icons/pencil'),
    ]);
  });
  beforeEach(() => {
    loads = [];
    // jsdom loads no images: the test reports the photo as 400 x 300 when the editor asks for it.
    vi.spyOn(HTMLImageElement.prototype, 'naturalWidth', 'get').mockReturnValue(400);
    vi.spyOn(HTMLImageElement.prototype, 'naturalHeight', 'get').mockReturnValue(300);
  });

  function renderCrop(rowsWithPhoto: Record<string, unknown>[]) {
    render(RichDeliverable, { props: {
      instanceId: id, surface: 'standalone', mediaUrlFor: (key: string) => `/media/${key}`,
      payload: {
        title: 'Fotky', actions: cropActions,
        media_manifest: { [`media_${'a'.repeat(32)}`]: { artifact_ref: photo, mime_type: 'image/jpeg' } },
        blocks: [{
          type: 'data_table', row_key: 'id', rows: rowsWithPhoto, columns: [{ key: 'id', label: 'Fotka' }],
          row_actions: [{ run: 'crop_photo', label: 'Výřez', icon: 'pencil', inputs: { media: 'id', crop: 'photo' } }],
        }],
      },
    } });
  }
  async function openForm(row: string) {
    await fireEvent.click(await screen.findByLabelText(`Výřez · ${row}`, { selector: 'summary' }));
    const form = await screen.findByRole('dialog', { name: `Výřez · ${row}` });
    return { form, submit: await within(form).findByRole('button', { name: 'Nastavit výřez' }) };
  }
  async function loadedPhoto(form: HTMLElement) {
    const image = await waitFor(() => {
      const found = form.querySelector<HTMLImageElement>('.crop-frame img');
      if (!found) throw new Error('crop editor not shown');
      return found;
    });
    await fireEvent.load(image);
    return image;
  }
  async function submitted(form: HTMLElement, submit: HTMLElement) {
    await waitFor(() => expect(submit).toBeEnabled());
    await fireEvent.click(submit);
    expect(within(form).queryByRole('alert')).toBeNull();
    await waitFor(() => expect(posted).toHaveLength(1), { timeout: 3000 });
    return posted[0].inputs;
  }

  it('starts from the row crop, zooms and submits the square in percent', async () => {
    renderCrop([{ id: 'M1', photo, photo_crop: [25, 0, 100, 100] }]);
    const { form, submit } = await openForm('M1');
    const image = await loadedPhoto(form);
    expect(image.getAttribute('src')).toMatch(new RegExp(`^/media/media_${'a'.repeat(32)}`));
    // Zoom 2 on a 400 x 300 photo: a 150 px square around the row crop's centre (250, 150).
    await fireEvent.input(within(form).getByRole('slider'), { target: { value: String(Math.log(2)) } });
    expect(await submitted(form, submit)).toEqual({ media: 'M1', crop: [43.75, 25, 81.25, 75] });
  });

  it('proposes the largest square when the row has no crop', async () => {
    renderCrop([{ id: 'M2', photo, photo_crop: null }]);
    const { form, submit } = await openForm('M2');
    await loadedPhoto(form);
    expect(await submitted(form, submit)).toEqual({ media: 'M2', crop: [12.5, 0, 87.5, 100] });
  });

  it('submits the square it shows when an untouched row crop is not square', async () => {
    // 160 x 240 px of a 400 x 300 photo: its centre 160 px square is shown and sent.
    renderCrop([{ id: 'M4', photo, photo_crop: [10, 10, 50, 90] }]);
    const { form, submit } = await openForm('M4');
    await loadedPhoto(form);
    expect(await submitted(form, submit)).toEqual({ media: 'M4', crop: [10, 23.33, 50, 76.67] });
  });

  it('cannot run without a photo the reader may load', async () => {
    renderCrop([{ id: 'M3', photo: `art_${'b'.repeat(32)}`, photo_crop: [10, 10, 60, 60] }]);
    const { form, submit } = await openForm('M3');
    expect(within(form).getByText('Výřez: there is no photo to crop.')).toBeVisible();
    await waitFor(() => expect(submit).toBeEnabled());
    await fireEvent.click(submit);
    expect(await within(form).findByRole('alert')).toHaveTextContent('Výřez needs a photo to crop.');
    expect(posted).toEqual([]);
  });

  it('drops a chosen crop when its photo stops loading', async () => {
    renderCrop([{ id: 'M5', photo, photo_crop: [10, 10, 60, 60] }]);
    const { form, submit } = await openForm('M5');
    const image = await loadedPhoto(form);
    await fireEvent.error(image);
    expect(within(form).getByText('Could not load the photo.')).toBeVisible();
    await waitFor(() => expect(submit).toBeEnabled());
    await fireEvent.click(submit);
    expect(await within(form).findByText('Výřez needs a photo to crop.')).toBeVisible();
    expect(posted).toEqual([]);
  });
});

describe('Rich actions panel', () => {
  beforeAll(async () => {
    await Promise.all([import('./ActionControl.svelte'), import('./blocks/ActionsBlock.svelte'), import('lucide-svelte/icons/plus')]);
  });

  it('shows only launcher buttons and runs the action from its dialog', async () => {
    render(RichDeliverable, { props: {
      instanceId: id, surface: 'standalone',
      payload: { title: 'Káva', actions, blocks: [{ type: 'actions', items: [
        { run: 'edit_purchase', label: 'Koupil jsem kávu', icon: 'plus' }, { run: 'rate' },
      ] }] },
    } });
    const launcher = await screen.findByRole('button', { name: 'Koupil jsem kávu' });
    expect(screen.getByRole('button', { name: 'Rate purchase' })).toBeVisible();
    // The overview holds no form fields until a launcher opens one.
    expect(screen.queryByLabelText('Káva')).toBeNull();

    await fireEvent.click(launcher);
    const dialog = await screen.findByRole('dialog', { name: 'Upravit nákup' });
    await fireEvent.input(within(dialog).getByLabelText('Káva'), { target: { value: 'Zoban' } });
    await fireEvent.input(within(dialog).getByLabelText('Gramy'), { target: { value: '250' } });
    const submit = within(dialog).getByRole('button', { name: 'Upravit nákup' });
    await waitFor(() => expect(submit).toBeEnabled());
    await fireEvent.click(submit);

    await waitFor(() => expect(posted).toHaveLength(1), { timeout: 3000 });
    expect(posted[0].inputs).toMatchObject({ kava: 'Zoban', gramy: 250 });
    // The form closes; the badge next to the launcher reports the run and the launcher waits for it.
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Upravit nákup' })).toBeNull());
    expect(screen.getByRole('button', { name: 'In progress · View run' })).toBeVisible();
    expect(screen.getByRole('button', { name: 'Koupil jsem kávu' })).toBeDisabled();
  });
});
