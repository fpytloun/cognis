<script lang="ts">
  import { getContext } from 'svelte';
  import X from 'lucide-svelte/icons/x';
  import Network from 'lucide-svelte/icons/network';
  import FileText from 'lucide-svelte/icons/file-text';
  import Download from 'lucide-svelte/icons/download';
  import ExternalLink from 'lucide-svelte/icons/external-link';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { isCompactViewport } from '$lib/stores/viewport';
  import type { RichBlock, RichMediaUrlFor } from '$lib/rich-deliverable';
  import { ACTION_OVERLAY_TARGET, type TableRowAction } from '../actions';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import { LIGHTBOX_LOAD_ERROR, lightboxOwner } from '../lightbox';
  import PersonAvatar from './PersonAvatar.svelte';
  import ProfileAction from './ProfileAction.svelte';
  import { genealogyCopy, lifeSpan, photoSource, photoUrl, profileDocument, rowsOf, toPerson, type Row } from './genealogy';
  import { knownPerson } from './registry';

  /** The selected person's card: a side panel on wide screens and a sheet on phones. */
  let { block, mediaUrlFor }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const live = getLiveContext();
  const liveState = live?.state;
  const viewer = getRichViewerContext();
  const overlayTarget = getContext<(() => HTMLElement | null) | undefined>(ACTION_OVERLAY_TARGET);
  const openLightbox = lightboxOwner();
  const copy = $derived(genealogyCopy(viewer?.language()));
  const param = $derived(String(block.param ?? ''));
  const current = $derived(String($liveState?.params[param] ?? ''));
  const personRow = $derived(rowsOf(block.person)[0]);
  // The evaluated rows describe the requested person only once its data has loaded.
  const loaded = $derived(!!current && String(personRow?.id ?? '') === current);
  const person = $derived(loaded && personRow ? toPerson(personRow, copy) : knownPerson(live, current) ?? null);
  const status = $derived(String(block.__data_status ?? 'fresh'));
  const missing = $derived(!!current && !$liveState?.loading && status === 'fresh' && !personRow && !knownPerson(live, current));
  const section = (name: string): Row[] => (loaded ? rowsOf(block[name]) : []);
  const facts = $derived(section('facts'));
  const events = $derived(section('events'));
  const relatives = $derived(section('relatives'));
  const photos = $derived(section('photos'));
  const documents = $derived(section('documents'));
  // Previews that failed (a PDF without a renderable first page) fall back to the file icon.
  let brokenPreviews = $state<Record<string, true>>({});
  const notes = $derived(section('notes'));
  const sources = $derived(section('sources'));
  const actionsOf = (value: unknown): TableRowAction[] => Array.isArray(value) ? value as TableRowAction[] : [];
  const sectionActions = (name: string) => actionsOf((block.section_actions as Record<string, unknown> | undefined)?.[name]);
  const rowActions = (name: string) => actionsOf((block.row_actions as Record<string, unknown> | undefined)?.[name]);
  const text = (value: unknown) => typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
  const groups = $derived([
    { relation: 'parent', title: copy.parents }, { relation: 'partner', title: copy.partners },
    { relation: 'sibling', title: copy.siblings }, { relation: 'child', title: copy.children },
  ].map(group => ({ ...group, rows: relatives.filter(row => row.relation === group.relation) })).filter(group => group.rows.length));

  function close() { if (param) live?.change(param, ''); }
  function openPerson(id: string) { if (param && id) live?.change(param, id); }
  function showInTree() {
    const focusParam = typeof block.focus_param === 'string' ? block.focus_param : '';
    if (!focusParam || !current) return;
    const id = current;
    live?.change(focusParam, id);
    close();
    if (typeof block.tree_page === 'string' && viewer?.currentPage() !== block.tree_page) viewer?.openPage?.(block.tree_page);
  }
  let photoError = $state('');
  async function openPhoto(index: number, event: Event) {
    photoError = '';
    // Slides are the photos the reader may load; the clicked row picks its own slide.
    const available = photos.map((row, rowIndex) => ({ row, rowIndex, src: photoSource(text(row.photo), mediaUrlFor) }))
      .filter(item => item.src);
    const images = available.map(({ row, src }) => ({ src, alt: text(row.caption) || copy.photoOf(person?.name ?? ''), caption: text(row.caption) || undefined }));
    try {
      await openLightbox(images, Math.max(0, available.findIndex(item => item.rowIndex === index)),
        { label: copy.photos, returnFocus: event.currentTarget as HTMLElement });
    } catch {
      photoError = LIGHTBOX_LOAD_ERROR;
    }
  }
  const vital = (label: string, date: unknown, place: unknown) => {
    const value = [text(date), text(place)].filter(Boolean).join(', ');
    return value ? { label, value } : null;
  };
  const vitals = $derived(person ? [
    vital(copy.born, person.row.birth_text ?? person.birth, person.row.birth_place),
    vital(copy.died, person.row.death_text ?? person.death, person.row.death_place),
  ].filter(item => item !== null) : []);
</script>

{#snippet sectionHeader(title: string, name: string, count: number)}
  <div class="profile-section-header">
    <h3>{title}{#if count}<span class="profile-count">{count}</span>{/if}</h3>
    {#if personRow && loaded}
      <div class="profile-section-actions">
        {#each sectionActions(name) as action, index (index)}<ProfileAction {action} row={personRow} launcher />{/each}
      </div>
    {/if}
  </div>
{/snippet}

{#snippet rowButtons(name: string, row: Row, label: string)}
  {#if rowActions(name).length}
    <span class="profile-row-actions">
      {#each rowActions(name) as action, index (index)}<ProfileAction {action} {row} {label} />{/each}
    </span>
  {/if}
{/snippet}

{#snippet profileBody()}
  {#if missing}
    <p class="profile-empty" role="status">{copy.notFound}</p>
  {:else if person}
    <header class="profile-hero">
      <PersonAvatar photo={person.photo} crop={person.crop} gender={person.gender} size={$isCompactViewport ? 96 : 120} width={320} {mediaUrlFor}
        label={person.photo ? copy.photoOf(person.name) : ''} />
      <div class="profile-identity">
        <h2>{person.name}</h2>
        {#if lifeSpan(person)}<p class="profile-span">{lifeSpan(person)}</p>{/if}
        {#if text(person.row.subtitle)}<p class="profile-subtitle">{text(person.row.subtitle)}</p>{/if}
        {#if vitals.length}
          <dl class="profile-vitals">
            {#each vitals as item (item.label)}<div><dt>{item.label}</dt><dd>{item.value}</dd></div>{/each}
          </dl>
        {/if}
      </div>
    </header>
    <div class="profile-actions">
      {#if typeof block.focus_param === 'string'}
        <Button variant="secondary" size="sm" class="gap-1.5" onclick={showInTree}><Network size={16} aria-hidden="true" />{copy.showInTree}</Button>
      {/if}
      {#if personRow && loaded}
        {#each actionsOf(block.actions) as action, index (index)}<ProfileAction {action} row={personRow} launcher />{/each}
      {/if}
    </div>

    {#if !loaded}
      <div class="profile-loading" role="status" aria-label={copy.loading}><span></span><span></span><span></span></div>
    {:else}
      {#if facts.length || sectionActions('facts').length}
        <section class="profile-section">
          {@render sectionHeader(copy.facts, 'facts', 0)}
          <dl class="profile-facts">
            {#each facts as row, index (index)}
              <div><dt>{text(row.label)}</dt><dd>{text(row.value)}{@render rowButtons('facts', row, text(row.label))}</dd></div>
            {/each}
          </dl>
        </section>
      {/if}

      {#if groups.length || sectionActions('relatives').length}
        <section class="profile-section">
          {@render sectionHeader(copy.family, 'relatives', 0)}
          {#each groups as group (group.relation)}
            <h4 class="profile-group-title">{group.title}</h4>
            <ul class="profile-relatives">
              {#each group.rows as row, index (`${text(row.id)}-${index}`)}
                {@const relative = toPerson(row, copy)}
                {#if relative}
                  <li>
                    <Button class="profile-relative" variant="ghost" size="inline" onclick={() => openPerson(relative.id)}
                      aria-label={`${relative.name}${lifeSpan(relative) ? `, ${lifeSpan(relative)}` : ''}`}>
                      <PersonAvatar photo={relative.photo} crop={relative.crop} gender={relative.gender} size={40} {mediaUrlFor} round />
                      <span class="profile-relative-text">
                        <span class="profile-relative-name">{relative.name}</span>
                        <span class="profile-muted">{[lifeSpan(relative), text(row.note)].filter(Boolean).join(' · ')}</span>
                      </span>
                    </Button>
                    {@render rowButtons('relatives', row, relative.name)}
                  </li>
                {/if}
              {/each}
            </ul>
          {/each}
        </section>
      {/if}

      {#if events.length || sectionActions('events').length}
        <section class="profile-section">
          {@render sectionHeader(copy.events, 'events', events.length)}
          <ol class="profile-timeline">
            {#each events as row, index (index)}
              <li>
                <span class="profile-event-date">{text(row.date)}</span>
                <span class="profile-event-body">
                  <span class="profile-event-label">{text(row.label)}</span>
                  {#if text(row.place)}<span class="profile-muted">{text(row.place)}</span>{/if}
                  {#if text(row.description)}<span class="profile-event-description">{text(row.description)}</span>{/if}
                </span>
                {@render rowButtons('events', row, [text(row.label), text(row.date)].filter(Boolean).join(' · '))}
              </li>
            {/each}
          </ol>
        </section>
      {/if}

      {#if photos.length || sectionActions('photos').length}
        <section class="profile-section">
          {@render sectionHeader(copy.photos, 'photos', photos.length)}
          <ul class="profile-photos">
            {#each photos as row, index (index)}
              {@const src = photoUrl(text(row.photo), mediaUrlFor, 320)}
              <li>
                {#if src}
                  <Button class="profile-photo" variant="ghost" size="inline" aria-label={`${copy.enlarge}${text(row.caption) ? `: ${text(row.caption)}` : ''}`}
                    onclick={(event) => openPhoto(index, event)}>
                    <img {src} alt={text(row.caption)} loading="lazy" decoding="async" />
                  </Button>
                {/if}
                {@render rowButtons('photos', row, text(row.caption) || copy.photos)}
              </li>
            {/each}
          </ul>
          {#if photoError}<p role="status" class="profile-muted">{photoError}</p>{/if}
        </section>
      {/if}

      {#if documents.length || sectionActions('documents').length}
        <section class="profile-section">
          {@render sectionHeader(copy.documents, 'documents', documents.length)}
          <ul class="profile-documents">
            {#each documents as row, index (index)}
              {@const file = profileDocument(row, mediaUrlFor)}
              <li>
                {#if file.src}
                  <a class="profile-document-preview" href={file.src} target="_blank" rel="noopener" tabindex="-1" aria-hidden="true">
                    {#if file.preview && !brokenPreviews[file.preview]}
                      <img src={file.preview} alt="" loading="lazy" decoding="async"
                        onerror={() => brokenPreviews = { ...brokenPreviews, [file.preview]: true }} />
                    {:else}
                      <FileText size={22} aria-hidden="true" />
                    {/if}
                  </a>
                {:else}
                  <span class="profile-document-preview" aria-hidden="true"><FileText size={22} /></span>
                {/if}
                <span class="profile-document-text">
                  {#if file.src}
                    <a class="profile-document-title" href={file.src} target="_blank" rel="noopener">{file.title}</a>
                  {:else}
                    <span class="profile-document-title">{file.title}</span>
                  {/if}
                  {#if file.meta}<span class="profile-muted">{file.meta}</span>{/if}
                  {#if !file.src}<span class="profile-muted">{copy.unavailable}</span>{/if}
                </span>
                <span class="profile-document-actions">
                  {#if file.src}
                    <a class="profile-document-button" href={file.src} target="_blank" rel="noopener"
                      aria-label={`${copy.openDocument}: ${file.title}`} title={copy.openDocument}><ExternalLink size={16} aria-hidden="true" /></a>
                    <a class="profile-document-button" href={file.src} download
                      aria-label={`${copy.download}: ${file.title}`} title={copy.download}><Download size={16} aria-hidden="true" /></a>
                  {/if}
                  {@render rowButtons('documents', row, file.title || copy.documents)}
                </span>
              </li>
            {/each}
          </ul>
        </section>
      {/if}

      {#if notes.length || sectionActions('notes').length}
        <section class="profile-section">
          {@render sectionHeader(copy.notes, 'notes', notes.length)}
          {#each notes as row, index (index)}
            <article class="profile-note">
              {#if text(row.title)}<h4 class="profile-group-title">{text(row.title)}</h4>{/if}
              <p>{text(row.text)}</p>
              {@render rowButtons('notes', row, text(row.title) || copy.notes)}
            </article>
          {/each}
        </section>
      {/if}

      {#if sources.length || sectionActions('sources').length}
        <section class="profile-section">
          {@render sectionHeader(copy.sources, 'sources', sources.length)}
          <ol class="profile-sources">
            {#each sources as row, index (index)}
              <li>
                <span class="profile-source-title">{text(row.title)}</span>
                {#if text(row.detail) || text(row.date)}<span class="profile-muted">{[text(row.detail), text(row.date)].filter(Boolean).join(' · ')}</span>{/if}
                {#if text(row.confidence)}<span class="profile-muted">{copy.confidence}: {text(row.confidence)}</span>{/if}
                {@render rowButtons('sources', row, text(row.title) || copy.sources)}
              </li>
            {/each}
          </ol>
        </section>
      {/if}
    {/if}
  {:else}
    <div class="profile-loading" role="status" aria-label={copy.loading}><span></span><span></span><span></span></div>
  {/if}
{/snippet}

{#if current && !viewer?.exportMode}
  <Sheet open label={person?.name ?? copy.open} onClose={close} side={$isCompactViewport ? 'bottom' : 'right'}
    class={$isCompactViewport ? 'genealogy-profile' : 'genealogy-profile w-[min(30rem,100vw)]'} maxHeight="94dvh"
    portalTarget={overlayTarget?.() ?? undefined}>
    {#snippet header()}
      <div class="profile-header">
        <span class="profile-header-title">{person?.name ?? ''}</span>
        <Button variant="ghost" size="icon" aria-label={copy.close} onclick={close}><X size={18} aria-hidden="true" /></Button>
      </div>
    {/snippet}
    {#snippet children()}
      <div class="genealogy-profile-body" data-rich-block-type="person_profile">{@render profileBody()}</div>
    {/snippet}
  </Sheet>
{/if}

<style>
  .profile-header { display: flex; align-items: center; justify-content: space-between; gap: .75rem; }
  .profile-header-title { min-width: 0; overflow: hidden; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
  .genealogy-profile-body { display: flex; flex-direction: column; gap: 1.25rem; padding-bottom: 1rem; }
  .profile-hero { display: flex; align-items: flex-start; gap: 1rem; }
  .profile-identity { display: flex; min-width: 0; flex-direction: column; gap: .25rem; }
  .profile-identity h2 { margin: 0; font-size: 1.375rem; font-weight: 650; line-height: 1.2; overflow-wrap: anywhere; }
  .profile-span { margin: 0; font-size: 1rem; font-variant-numeric: tabular-nums; opacity: .8; }
  .profile-subtitle { margin: 0; font-size: .875rem; opacity: .75; }
  .profile-vitals { display: grid; gap: .2rem; margin: .35rem 0 0; font-size: .875rem; }
  .profile-vitals div { display: flex; gap: .4rem; }
  .profile-vitals dt { min-width: 4.5rem; opacity: .65; }
  .profile-vitals dd { margin: 0; }
  .profile-actions { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
  .profile-section { display: flex; flex-direction: column; gap: .6rem; padding-top: 1rem; border-top: 1px solid var(--rich-line, rgb(var(--color-separator))); }
  .profile-section-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .5rem; }
  .profile-section-header h3 { display: flex; align-items: baseline; gap: .45rem; margin: 0; font-size: 1rem; font-weight: 650; }
  .profile-count { font-size: .8125rem; font-weight: 500; font-variant-numeric: tabular-nums; opacity: .6; }
  .profile-section-actions { display: flex; flex-wrap: wrap; gap: .4rem; }
  .profile-group-title { margin: .25rem 0 0; font-size: .75rem; font-weight: 600; letter-spacing: .04em; text-transform: uppercase; opacity: .6; }
  .profile-muted { font-size: .8125rem; opacity: .7; }
  .profile-facts { display: grid; gap: .35rem; margin: 0; font-size: .9375rem; }
  .profile-facts div { display: grid; grid-template-columns: minmax(6rem, 35%) 1fr; gap: .75rem; }
  .profile-facts dt { opacity: .65; }
  .profile-facts dd { display: flex; align-items: flex-start; justify-content: space-between; gap: .5rem; margin: 0; overflow-wrap: anywhere; }
  .profile-relatives { display: grid; grid-template-columns: repeat(auto-fill, minmax(13rem, 1fr)); gap: .35rem; margin: 0; padding: 0; list-style: none; }
  .profile-relatives li { display: flex; align-items: center; gap: .25rem; min-width: 0; }
  .profile-relatives :global(.profile-relative) {
    display: flex; flex: 1; align-items: center; justify-content: flex-start; gap: .6rem; min-width: 0; padding: .35rem;
    border-radius: .6rem; color: inherit; text-align: start;
  }
  .profile-relatives :global(.profile-relative:hover) { background: var(--rich-accent-soft, rgb(var(--color-accent) / .1)); }
  .profile-relative-text { display: flex; min-width: 0; flex-direction: column; }
  .profile-relative-name { overflow: hidden; font-size: .9375rem; font-weight: 550; text-overflow: ellipsis; white-space: nowrap; }
  .profile-timeline { position: relative; display: flex; flex-direction: column; gap: .1rem; margin: 0; padding: 0; list-style: none; }
  .profile-timeline li {
    position: relative; display: grid; grid-template-columns: 6.5rem 1fr auto; gap: .75rem; padding: .45rem 0 .45rem 0;
  }
  .profile-timeline li::before {
    content: ''; position: absolute; left: 6.95rem; top: .95rem; width: .5rem; height: .5rem; border-radius: 50%;
    background: var(--rich-accent, rgb(var(--color-accent)));
  }
  .profile-timeline li::after {
    content: ''; position: absolute; left: calc(7.2rem - .5px); top: 1.6rem; bottom: -.6rem; width: 1px;
    background: var(--rich-line, rgb(var(--color-separator)));
  }
  .profile-timeline li:last-child::after { display: none; }
  .profile-event-date { font-size: .8125rem; font-variant-numeric: tabular-nums; line-height: 1.6; opacity: .75; }
  .profile-event-body { display: flex; min-width: 0; flex-direction: column; gap: .1rem; padding-left: 1rem; }
  .profile-event-label { font-weight: 600; }
  .profile-event-description { font-size: .875rem; overflow-wrap: anywhere; }
  .profile-row-actions { display: inline-flex; flex: none; align-items: center; gap: .1rem; }
  .profile-photos { display: grid; grid-template-columns: repeat(auto-fill, minmax(6.5rem, 1fr)); gap: .5rem; margin: 0; padding: 0; list-style: none; }
  .profile-photos li { position: relative; display: flex; flex-direction: column; gap: .2rem; }
  .profile-photos :global(.profile-photo) { display: block; aspect-ratio: 1; overflow: hidden; padding: 0; border-radius: .6rem; cursor: zoom-in; }
  .profile-photos img { display: block; width: 100%; height: 100%; object-fit: cover; object-position: 50% 30%; }
  .profile-photos .profile-row-actions { position: absolute; top: .2rem; right: .2rem; border-radius: .5rem; background: var(--rich-surface-raised, rgb(var(--color-surface))); }
  .profile-documents { display: flex; flex-direction: column; gap: .5rem; margin: 0; padding: 0; list-style: none; }
  .profile-documents li { display: flex; align-items: center; gap: .75rem; min-width: 0; }
  .profile-document-preview {
    display: flex; flex: none; align-items: center; justify-content: center; width: 3.5rem; height: 4.5rem; overflow: hidden;
    border: 1px solid var(--rich-line, rgb(var(--color-separator))); border-radius: .4rem;
    background: var(--rich-surface-wash, rgb(var(--color-inset))); color: inherit; opacity: .9;
  }
  .profile-document-preview img { display: block; width: 100%; height: 100%; object-fit: cover; object-position: top; }
  .profile-document-text { display: flex; flex: 1; min-width: 0; flex-direction: column; gap: .1rem; }
  .profile-document-title { font-weight: 550; color: inherit; overflow-wrap: anywhere; text-decoration: none; }
  a.profile-document-title:hover { text-decoration: underline; }
  .profile-document-actions { display: inline-flex; flex: none; align-items: center; gap: .1rem; }
  .profile-document-button {
    display: inline-flex; align-items: center; justify-content: center; width: 2.25rem; height: 2.25rem;
    border-radius: .5rem; color: inherit; opacity: .75;
  }
  .profile-document-button:hover, .profile-document-button:focus-visible { background: var(--rich-accent-soft, rgb(var(--color-accent) / .1)); opacity: 1; }
  .profile-note p { margin: .2rem 0 0; font-size: .9375rem; line-height: 1.55; white-space: pre-line; overflow-wrap: anywhere; }
  .profile-note { display: flex; flex-direction: column; }
  .profile-sources { display: flex; flex-direction: column; gap: .6rem; margin: 0; padding-left: 1.2rem; }
  .profile-sources li { display: flex; flex-direction: column; gap: .1rem; }
  .profile-source-title { font-weight: 550; overflow-wrap: anywhere; }
  .profile-empty { margin: 2rem 0; text-align: center; opacity: .7; }
  .profile-loading { display: flex; flex-direction: column; gap: .6rem; padding-top: .5rem; }
  .profile-loading span { height: 1rem; border-radius: .4rem; background: var(--rich-surface-wash, rgb(var(--color-inset))); animation: profile-pulse 1.2s ease-in-out infinite; }
  .profile-loading span:nth-child(2) { width: 80%; }
  .profile-loading span:nth-child(3) { width: 60%; }
  @keyframes profile-pulse { 50% { opacity: .5; } }
  @media (max-width: 480px) {
    .profile-timeline li { grid-template-columns: 5rem 1fr auto; }
    .profile-timeline li::before { left: 5.45rem; }
    .profile-timeline li::after { left: calc(5.7rem - .5px); }
  }
  @media (prefers-reduced-motion: reduce) { .profile-loading span { animation: none; } }
</style>
