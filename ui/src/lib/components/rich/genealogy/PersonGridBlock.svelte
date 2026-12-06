<script lang="ts">
  import Search from 'lucide-svelte/icons/search';
  import Button from '$lib/components/ui/Button.svelte';
  import SegmentedControl from '$lib/components/ui/SegmentedControl.svelte';
  import { blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import PersonAvatar from './PersonAvatar.svelte';
  import { fold, genealogyCopy, lifeSpan, rowsOf, toPerson, type Person } from './genealogy';
  import { rememberPeople } from './registry';

  /** Searchable cards of people; a card opens the person's profile. */
  let { block, mediaUrlFor }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const live = getLiveContext();
  const viewer = getRichViewerContext();
  const copy = $derived(genealogyCopy(viewer?.language()));
  const openParam = $derived(typeof block.open_param === 'string' ? block.open_param : '');
  const people = $derived(rowsOf(block.people).map(row => toPerson(row, copy)).filter((person): person is Person => !!person));
  $effect(() => rememberPeople(live, people));
  const PAGE = 120;
  let query = $state('');
  let withPhoto = $state(false);
  let sort = $state<'surname' | 'name' | 'birth'>('surname');
  let shown = $state(PAGE);
  const year = (value: string) => Number.parseInt(/\d{3,4}/.exec(value)?.[0] ?? '', 10);
  const text = (value: unknown) => typeof value === 'string' ? value : '';
  const filtered = $derived.by(() => {
    const needle = fold(query.trim());
    const list = people.filter(person => (!withPhoto || person.photo)
      && (!needle || fold([person.name, text(person.row.place), person.birth, person.death].join(' ')).includes(needle)));
    const collator = new Intl.Collator(viewer?.language() ?? undefined, { sensitivity: 'base' });
    const surname = (person: Person) => text(person.row.surname) || person.name.split(' ').at(-1) || '';
    return list.sort((a, b) => sort === 'birth'
      ? (Number.isNaN(year(a.birth)) ? 1 : 0) - (Number.isNaN(year(b.birth)) ? 1 : 0) || year(a.birth) - year(b.birth) || collator.compare(a.name, b.name)
      : sort === 'surname' ? collator.compare(surname(a), surname(b)) || collator.compare(a.name, b.name)
      : collator.compare(a.name, b.name));
  });
  $effect(() => { void query; void withPhoto; void sort; shown = PAGE; });
  function open(id: string) { if (openParam) live?.change(openParam, id); }
  const title = $derived(blockTitle(block));
</script>

<section class="person-grid" data-rich-block-type="person_grid" aria-label={title || copy.people(people.length)}>
  {#if title}<h3 class="person-grid-title">{title}</h3>{/if}
  <div class="person-grid-controls">
    <label class="person-grid-search">
      <Search size={16} aria-hidden="true" />
      <input type="search" bind:value={query} placeholder={copy.search} aria-label={copy.search} />
    </label>
    <SegmentedControl label={copy.sort} value={sort} onchange={(value) => sort = value}
      options={[{ value: 'surname', label: copy.sortSurname }, { value: 'name', label: copy.sortName }, { value: 'birth', label: copy.sortBirth }]} />
    <label class="person-grid-toggle"><input type="checkbox" bind:checked={withPhoto} />{copy.withPhoto}</label>
    <span class="person-grid-count" role="status">{copy.people(filtered.length)}</span>
  </div>
  {#if block.__data_status === 'loading'}
    <p class="person-grid-empty" role="status">{copy.loading}</p>
  {:else if !filtered.length}
    <p class="person-grid-empty">{query ? copy.noMatch : copy.empty}</p>
  {:else}
    <ul class="person-grid-list">
      {#each filtered.slice(0, shown) as person (person.id)}
        <li>
          <Button class="person-grid-card" variant="ghost" size="inline" onclick={() => open(person.id)} disabled={!openParam}
            aria-label={`${person.name}${lifeSpan(person) ? `, ${lifeSpan(person)}` : ''}`}>
            <PersonAvatar photo={person.photo} crop={person.crop} gender={person.gender} size={64} {mediaUrlFor} />
            <span class="person-grid-text">
              <span class="person-grid-name">{person.name}</span>
              {#if lifeSpan(person)}<span class="person-grid-muted">{lifeSpan(person)}</span>{/if}
              {#if text(person.row.place)}<span class="person-grid-muted">{text(person.row.place)}</span>{/if}
            </span>
          </Button>
        </li>
      {/each}
    </ul>
    {#if filtered.length > shown}
      <Button variant="secondary" size="sm" onclick={() => shown += PAGE * 2}>{copy.showAll(filtered.length)}</Button>
    {/if}
  {/if}
</section>

<style>
  .person-grid { display: flex; min-width: 0; flex-direction: column; gap: var(--rich-space-3, .75rem); }
  .person-grid-title { margin: 0; }
  .person-grid-controls { display: flex; flex-wrap: wrap; align-items: center; gap: .6rem 1rem; }
  .person-grid-search {
    display: flex; flex: 1 1 16rem; align-items: center; gap: .45rem; max-width: 26rem; padding: 0 .7rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-muted);
  }
  .person-grid-search:focus-within { border-color: var(--rich-accent); }
  .person-grid-search input { flex: 1; min-width: 0; min-height: 2.5rem; border: 0; background: transparent; color: var(--rich-text); font-size: max(16px, var(--rich-fs-sm, .875rem)); outline: none; }
  .person-grid-toggle { display: inline-flex; align-items: center; gap: .4rem; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .person-grid-count { margin-left: auto; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); font-variant-numeric: tabular-nums; }
  .person-grid-empty { margin: 1rem 0; color: var(--rich-text-secondary); }
  .person-grid-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr)); gap: .6rem; margin: 0; padding: 0; list-style: none; }
  .person-grid-list :global(.person-grid-card) {
    display: flex; align-items: center; justify-content: flex-start; gap: .75rem; width: 100%; padding: .55rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-text); text-align: start;
  }
  .person-grid-list :global(.person-grid-card:hover) { border-color: var(--rich-accent); }
  .person-grid-text { display: flex; min-width: 0; flex-direction: column; gap: .15rem; }
  .person-grid-name { overflow: hidden; font-weight: var(--rich-fw-semibold, 600); text-overflow: ellipsis; white-space: nowrap; }
  .person-grid-muted { overflow: hidden; color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); text-overflow: ellipsis; white-space: nowrap; }
  @media (max-width: 640px) {
    .person-grid-list { grid-template-columns: 1fr; }
    .person-grid-count { margin-left: 0; }
  }
</style>
