<script lang="ts">
  import Button from '$lib/components/ui/Button.svelte';
  import { blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import { LIGHTBOX_LOAD_ERROR, lightboxOwner } from '../lightbox';
  import { fold, genealogyCopy, photoSource, photoUrl, rowsOf } from './genealogy';

  /** A photo wall; rows repeat a photo once per pictured person, shown once with every person linked. */
  let { block, mediaUrlFor }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const live = getLiveContext();
  const viewer = getRichViewerContext();
  const openLightbox = lightboxOwner();
  const copy = $derived(genealogyCopy(viewer?.language()));
  const openParam = $derived(typeof block.open_param === 'string' ? block.open_param : '');
  const text = (value: unknown) => typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
  interface Photo { photo: string; caption: string; date: string; people: { id: string; name: string }[] }
  const photos = $derived.by(() => {
    const byPhoto = new Map<string, Photo>();
    for (const row of rowsOf(block.photos)) {
      const photo = text(row.photo);
      // A wall shows only photos this reader may load, so grid and lightbox stay in step.
      if (!photoSource(photo, mediaUrlFor)) continue;
      const entry = byPhoto.get(photo) ?? { photo, caption: text(row.caption), date: text(row.date), people: [] };
      const id = text(row.person);
      if (id && !entry.people.some(person => person.id === id)) entry.people.push({ id, name: text(row.person_name) || id });
      byPhoto.set(photo, entry);
    }
    return [...byPhoto.values()];
  });
  const PAGE = 90;
  let query = $state('');
  let shown = $state(PAGE);
  const filtered = $derived.by(() => {
    const needle = fold(query.trim());
    return needle ? photos.filter(photo => fold([photo.caption, photo.date, ...photo.people.map(person => person.name)].join(' ')).includes(needle)) : photos;
  });
  $effect(() => { void query; shown = PAGE; });
  let error = $state('');
  async function open(index: number, event: Event) {
    error = '';
    const images = filtered.map(photo => ({
      src: photoSource(photo.photo, mediaUrlFor),
      alt: photo.caption || photo.people.map(person => person.name).join(', ') || copy.photos,
      caption: [photo.caption, photo.date, photo.people.map(person => person.name).join(', ')].filter(Boolean).join(' · ') || undefined,
    }));
    try {
      await openLightbox(images, index, { label: blockTitle(block) || copy.photos, returnFocus: event.currentTarget as HTMLElement });
    } catch {
      error = LIGHTBOX_LOAD_ERROR;
    }
  }
  function openPerson(id: string) { if (openParam) live?.change(openParam, id); }
  const title = $derived(blockTitle(block));
</script>

<section class="photo-grid" data-rich-block-type="photo_grid" aria-label={title || copy.photos}>
  {#if title}<h3 class="photo-grid-title">{title}</h3>{/if}
  <div class="photo-grid-controls">
    <input class="photo-grid-search" type="search" bind:value={query} placeholder={copy.search} aria-label={copy.search} />
    <span class="photo-grid-count" role="status">{copy.photoCount(filtered.length)}</span>
  </div>
  {#if block.__data_status === 'loading'}
    <p class="photo-grid-empty" role="status">{copy.loading}</p>
  {:else if !filtered.length}
    <p class="photo-grid-empty">{query ? copy.noMatch : copy.empty}</p>
  {:else}
    <ul class="photo-grid-list">
      {#each filtered.slice(0, shown) as photo, index (photo.photo)}
        {@const src = photoUrl(photo.photo, mediaUrlFor, 320)}
        <li>
          <figure>
            {#if src}
              <Button class="photo-grid-open" variant="ghost" size="inline" aria-label={`${copy.enlarge}${photo.caption ? `: ${photo.caption}` : ''}`}
                onclick={(event) => open(index, event)}>
                <img {src} alt={photo.caption || photo.people.map(person => person.name).join(', ')} loading="lazy" decoding="async" />
              </Button>
            {/if}
            <figcaption>
              {#if photo.caption}<span class="photo-grid-caption">{photo.caption}</span>{/if}
              {#if photo.people.length}
                <span class="photo-grid-people">
                  {#each photo.people as person, position (person.id)}
                    {#if openParam}<Button variant="link" size="inline" onclick={() => openPerson(person.id)}>{person.name}</Button>{:else}{person.name}{/if}{position < photo.people.length - 1 ? ', ' : ''}
                  {/each}
                </span>
              {/if}
            </figcaption>
          </figure>
        </li>
      {/each}
    </ul>
    {#if filtered.length > shown}
      <Button variant="secondary" size="sm" onclick={() => shown += PAGE * 2}>{copy.showAll(filtered.length)}</Button>
    {/if}
  {/if}
  {#if error}<p role="status">{error}</p>{/if}
</section>

<style>
  .photo-grid { display: flex; min-width: 0; flex-direction: column; gap: var(--rich-space-3, .75rem); }
  .photo-grid-title { margin: 0; }
  .photo-grid-controls { display: flex; flex-wrap: wrap; align-items: center; gap: .6rem 1rem; }
  .photo-grid-search {
    flex: 1 1 16rem; max-width: 26rem; min-height: 2.5rem; padding: 0 .75rem; border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-text); font-size: max(16px, var(--rich-fs-sm, .875rem));
  }
  .photo-grid-search:focus { border-color: var(--rich-accent); outline: none; }
  .photo-grid-count { color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); font-variant-numeric: tabular-nums; }
  .photo-grid-empty { margin: 1rem 0; color: var(--rich-text-secondary); }
  .photo-grid-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(10.5rem, 1fr)); gap: .75rem; margin: 0; padding: 0; list-style: none; }
  .photo-grid-list figure { display: flex; flex-direction: column; gap: .35rem; margin: 0; }
  .photo-grid-list :global(.photo-grid-open) {
    display: block; aspect-ratio: 1; overflow: hidden; padding: 0; border-radius: var(--rich-radius-md, .5rem);
    background: var(--rich-surface-wash); cursor: zoom-in;
  }
  .photo-grid-list img { display: block; width: 100%; height: 100%; object-fit: cover; transition: transform 200ms; }
  .photo-grid-list :global(.photo-grid-open:hover img) { transform: scale(1.03); }
  .photo-grid-list figcaption { display: flex; flex-direction: column; gap: .1rem; font-size: var(--rich-fs-xs, .75rem); line-height: 1.35; }
  .photo-grid-caption { color: var(--rich-text); overflow-wrap: anywhere; }
  .photo-grid-people { color: var(--rich-text-secondary); }
  @media (max-width: 640px) { .photo-grid-list { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .35rem; } .photo-grid-list figcaption { display: none; } }
  @media (prefers-reduced-motion: reduce) { .photo-grid-list img { transition: none; } }
</style>
