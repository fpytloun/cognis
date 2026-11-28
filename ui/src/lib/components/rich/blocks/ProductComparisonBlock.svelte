<script lang="ts">
  import { blockText, blockTitle, richMediaDisplayUrl, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import Button from '../../ui/Button.svelte';
  import { LIGHTBOX_LOAD_ERROR, lightboxOwner } from '../lightbox';
  import { formatPrice, productCriteria, productsOf, type Product, type ProductCriterion } from './product-comparison';
  const openLightbox = lightboxOwner();

  export let block: RichBlock;
  export let mediaUrlFor: RichMediaUrlFor = () => '';

  let previewError = '';
  const active: Record<string, number> = {};
  const strips: Record<string, HTMLElement> = {};

  $: locale = blockText(block, 'locale') || undefined;
  $: ctaLabel = blockText(block, 'cta_label') || 'Shop';
  $: criteria = productCriteria(block);
  $: products = productsOf(block, mediaUrlFor);
  $: cardCriteria = criteria.filter((criterion) => criterion.kind !== 'price').slice(0, 4);
  $: tableProducts = products.length > 1 && criteria.length ? products : [];

  function cellText(product: Product, criterion: ProductCriterion): string {
    if (criterion.kind === 'price') return product.price ? formatPrice(product.price, locale) : '';
    return product.values[criterion.key]?.label ?? '';
  }

  function score(product: Product, criterion: ProductCriterion): number | undefined {
    return criterion.kind === 'rating' ? product.values[criterion.key]?.score : undefined;
  }

  function scoreLabel(value: number, max: number): string {
    return `${value} / ${max}`;
  }

  function onStripScroll(product: Product) {
    const strip = strips[product.id];
    if (!strip?.clientWidth) return;
    active[product.id] = Math.round(strip.scrollLeft / strip.clientWidth);
  }

  function showImage(product: Product, index: number) {
    const strip = strips[product.id];
    active[product.id] = index;
    strip?.scrollTo({ left: index * strip.clientWidth, behavior: 'smooth' });
  }

  async function enlarge(product: Product, index: number, event: Event) {
    previewError = '';
    try {
      await openLightbox(product.images, index, { label: product.title, returnFocus: event.currentTarget as HTMLElement });
    } catch {
      previewError = LIGHTBOX_LOAD_ERROR;
    }
  }
</script>

<section class="rich-products" data-rich-block-type="product_comparison" aria-label={blockTitle(block) || 'Products'}>
  {#if blockTitle(block)}<h4 class="rich-products-title">{blockTitle(block)}</h4>{/if}
  {#if blockText(block, 'dek')}<p class="rich-products-dek">{blockText(block, 'dek')}</p>{/if}

  <ol class="rich-product-cards">
    {#each products as product, productIndex (product.id)}
      <li>
        <article class="rich-product" class:recommended={product.recommended} data-product-id={product.id}>
          {#if product.images.length}
            <div class="rich-product-media">
              <div class="rich-product-strip" bind:this={strips[product.id]} on:scroll={() => onStripScroll(product)}>
                {#each product.images as image, index (index)}
                  <a class="rich-product-photo" href={image.src} aria-label={`Enlarge image: ${image.alt || product.title}`}
                    on:click|preventDefault={(event) => enlarge(product, index, event)}>
                    <img src={richMediaDisplayUrl(image.src, 960)} alt={image.alt}
                      loading={index || productIndex ? 'lazy' : 'eager'} decoding="async" />
                  </a>
                {/each}
              </div>
              {#if product.images.length > 1}
                <div class="rich-product-thumbs" role="group" aria-label={`${product.title}: images`}>
                  {#each product.images as image, index (index)}
                    <Button variant="ghost" size="inline" class={`rich-product-thumb${(active[product.id] ?? 0) === index ? ' current' : ''}`}
                      aria-label={`Image ${index + 1} of ${product.images.length}`} aria-current={(active[product.id] ?? 0) === index ? 'true' : undefined}
                      onclick={() => showImage(product, index)}>
                      <img src={richMediaDisplayUrl(image.src, 160)} alt="" loading="lazy" decoding="async" />
                    </Button>
                  {/each}
                </div>
              {/if}
            </div>
          {/if}
          <div class="rich-product-body">
            {#if product.recommended || product.badge}
              <p class="rich-product-badge" class:recommended={product.recommended}>{product.badge || 'Recommended'}</p>
            {/if}
            <h5 class="rich-product-name">{product.title}</h5>
            {#if product.brand}<p class="rich-product-brand">{product.brand}</p>{/if}
            {#if product.price || product.shop}
              <p class="rich-product-price">
                {#if product.price}<strong>{formatPrice(product.price, locale)}</strong>{/if}
                {#if product.price?.note}<span class="rich-product-price-note">{product.price.note}</span>{/if}
                {#if product.shop}<span class="rich-product-shop">{product.shop}</span>{/if}
              </p>
            {/if}
            {#if product.summary}<p class="rich-product-summary">{product.summary}</p>{/if}
            {#if cardCriteria.some((criterion) => product.values[criterion.key])}
              <ul class="rich-product-chips">
                {#each cardCriteria as criterion (criterion.key)}
                  {@const value = product.values[criterion.key]}
                  {#if value}
                    <li title={value.note || undefined}>
                      <span class="rich-product-chip-label">{criterion.label}</span>
                      {#if score(product, criterion) !== undefined}
                        <span class="rich-product-score" role="img" aria-label={scoreLabel(score(product, criterion) ?? 0, criterion.max)}
                          style:--score={(score(product, criterion) ?? 0) / criterion.max}></span>
                      {/if}
                      {#if value.label}<strong>{value.label}</strong>{/if}
                    </li>
                  {/if}
                {/each}
              </ul>
            {/if}
            {#if product.pros.length || product.cons.length}
              <ul class="rich-product-proscons">
                {#each product.pros as pro, index (index)}<li class="pro"><span aria-hidden="true">+</span><span class="sr-only">Pro: </span>{pro}</li>{/each}
                {#each product.cons as con, index (index)}<li class="con"><span aria-hidden="true">−</span><span class="sr-only">Con: </span>{con}</li>{/each}
              </ul>
            {/if}
            {#if product.href}
              <a class="rich-product-link" href={product.href} target="_blank" rel="noopener noreferrer"
                aria-label={`${ctaLabel}: ${product.title}${product.shop ? ` (${product.shop})` : ''}`}>{ctaLabel} <span aria-hidden="true">↗</span></a>
            {/if}
          </div>
        </article>
      </li>
    {/each}
  </ol>

  {#if tableProducts.length}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users must be able to scroll the table.) -->
    <div class="rich-product-table-scroll" role="region" aria-label={`${blockTitle(block) || 'Products'}: comparison`} tabindex="0">
      <table class="rich-product-table">
        <thead>
          <tr>
            <td></td>
            {#each tableProducts as product (product.id)}
              <th scope="col" class:recommended={product.recommended}>
                {#if product.images[0]}<img src={richMediaDisplayUrl(product.images[0].src, 320)} alt="" loading="lazy" decoding="async" />{/if}
                <span>{product.title}</span>
                {#if product.recommended}<span class="rich-product-badge recommended">{product.badge || 'Recommended'}</span>{/if}
              </th>
            {/each}
          </tr>
        </thead>
        <tbody>
          {#each criteria as criterion (criterion.key)}
            <tr>
              <th scope="row">{criterion.label}</th>
              {#each tableProducts as product (product.id)}
                {@const value = product.values[criterion.key]}
                <td class:recommended={product.recommended}>
                  {#if score(product, criterion) !== undefined}
                    <span class="rich-product-score" role="img" aria-label={scoreLabel(score(product, criterion) ?? 0, criterion.max)}
                      style:--score={(score(product, criterion) ?? 0) / criterion.max}></span>
                  {/if}
                  {#if cellText(product, criterion)}<span class="rich-product-cell">{cellText(product, criterion)}</span>{/if}
                  {#if value?.note}<span class="rich-product-note">{value.note}</span>{/if}
                  {#if !value && criterion.kind !== 'price'}<span class="rich-product-empty" aria-label="No data">—</span>{/if}
                </td>
              {/each}
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
  {#if previewError}<p role="status">{previewError}</p>{/if}
</section>

<style>
  .rich-products { min-width: 0; max-width: 100%; }
  .rich-products-title { margin: 0 0 var(--rich-space-2, .5rem); }
  .rich-products-dek { margin: 0 0 var(--rich-space-3); color: var(--rich-text-secondary); }
  .rich-product-cards {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 21rem), 1fr));
    gap: var(--rich-space-4, 1rem); margin: 0 0 var(--rich-space-5, 1.5rem); padding: 0; list-style: none;
  }
  .rich-product-cards > li { min-width: 0; display: flex; }
  .rich-product {
    display: flex; flex-direction: column; width: 100%; min-width: 0; overflow: hidden;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-lg);
    background: var(--rich-surface-raised); font-family: var(--rich-font-sans);
  }
  .rich-product.recommended {
    border-color: var(--rich-tone-success-accent);
    box-shadow: 0 0 0 1px var(--rich-tone-success-accent), 0 10px 28px var(--rich-shadow, transparent);
  }
  .rich-product-media { position: relative; background: var(--rich-surface-wash); }
  .rich-product-strip {
    display: flex; overflow-x: auto; scroll-snap-type: x mandatory; overscroll-behavior-x: contain; scrollbar-width: none;
  }
  .rich-product-strip::-webkit-scrollbar { display: none; }
  .rich-product-photo {
    position: relative; display: block; flex: 0 0 100%; scroll-snap-align: start; cursor: zoom-in; aspect-ratio: 4 / 3;
  }
  .rich-product-photo:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: -2px; }
  /* Out of flow, so the photo never feeds intrinsic sizing back into the strip.
     A percentage height here made WebKit relayout every card on each keystroke. */
  .rich-product-photo img { position: absolute; inset: 0; display: block; width: 100%; height: 100%; object-fit: cover; }
  .rich-product-thumbs { display: flex; gap: .375rem; overflow-x: auto; padding: .5rem .75rem 0; scrollbar-width: none; }
  .rich-product-thumbs :global(.rich-product-thumb) {
    flex: 0 0 auto; width: 3rem; height: 2.25rem; overflow: hidden; border: 2px solid transparent;
    border-radius: var(--rich-radius-xs); opacity: .7;
  }
  .rich-product-thumbs :global(.rich-product-thumb.current) { border-color: var(--rich-accent); opacity: 1; }
  .rich-product-thumbs img { width: 100%; height: 100%; object-fit: cover; }
  .rich-product-body { display: flex; flex: 1; flex-direction: column; gap: .5rem; padding: var(--rich-density-pad, 1rem); }
  .rich-product-body > * { margin: 0; }
  .rich-product-badge {
    align-self: flex-start; border-radius: var(--rich-radius-pill); padding: .15rem .6rem;
    background: var(--rich-tone-neutral-bg); color: var(--rich-tone-neutral-fg);
    font-size: var(--rich-fs-xs); font-weight: var(--rich-fw-semibold); letter-spacing: .01em;
  }
  .rich-product-badge.recommended { background: var(--rich-tone-success-accent); color: var(--rich-surface-solid); }
  .rich-product-name { font-family: var(--rich-font-sans); font-size: var(--rich-fs-lg); font-weight: var(--rich-fw-semibold); line-height: var(--rich-lh-snug); }
  .rich-product-brand { color: var(--rich-muted); font-size: var(--rich-fs-sm); }
  .rich-product-price { display: flex; flex-wrap: wrap; align-items: baseline; gap: .25rem .6rem; }
  .rich-product-price strong { font-size: var(--rich-fs-md); font-variant-numeric: tabular-nums; }
  .rich-product-price-note { border-radius: var(--rich-radius-xs); padding: 0 .35rem; background: var(--rich-tone-warning-bg); color: var(--rich-tone-warning-fg); font-size: var(--rich-fs-xs); }
  .rich-product-shop { color: var(--rich-muted); font-size: var(--rich-fs-xs); }
  .rich-product-summary { color: var(--rich-text-secondary); line-height: var(--rich-lh-normal); }
  .rich-product-chips { display: flex; flex-wrap: wrap; gap: .375rem; padding: 0; list-style: none; }
  .rich-product-chips li {
    display: inline-flex; flex-wrap: wrap; align-items: center; gap: .125rem .375rem; max-width: 100%;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-sm); padding: .2rem .5rem; font-size: var(--rich-fs-xs);
  }
  .rich-product-chip-label { color: var(--rich-muted); white-space: nowrap; }
  .rich-product-score {
    --dot: .5rem; flex: none; display: inline-block; width: calc(var(--dot) * 5 + 4 * .1875rem); height: var(--dot);
    background:
      linear-gradient(90deg, var(--rich-accent) calc(var(--score) * 100%), transparent 0) ,
      var(--rich-line);
    -webkit-mask: radial-gradient(circle at center, black calc(var(--dot) / 2 - .5px), transparent calc(var(--dot) / 2)) 0 0 / calc(var(--dot) + .1875rem) var(--dot) repeat-x;
    mask: radial-gradient(circle at center, black calc(var(--dot) / 2 - .5px), transparent calc(var(--dot) / 2)) 0 0 / calc(var(--dot) + .1875rem) var(--dot) repeat-x;
  }
  .rich-product-proscons { display: grid; gap: .25rem; padding: 0; list-style: none; font-size: var(--rich-fs-sm); line-height: var(--rich-lh-normal); }
  .rich-product-proscons li { display: grid; grid-template-columns: 1rem 1fr; }
  .rich-product-proscons li > span:first-child { font-weight: var(--rich-fw-bold); }
  .rich-product-proscons .pro > span:first-child { color: var(--rich-tone-success-fg); }
  .rich-product-proscons .con > span:first-child { color: var(--rich-tone-danger-fg); }
  .rich-product-link {
    align-self: flex-start; margin-top: auto; display: inline-flex; align-items: center; gap: .3rem; min-height: 2.5rem;
    border-radius: var(--rich-radius-md); padding: .5rem 1rem; background: var(--rich-accent); color: var(--rich-surface-solid);
    font-weight: var(--rich-fw-semibold); text-decoration: none;
  }
  .rich-product:not(.recommended) .rich-product-link { border: 1px solid var(--rich-line); background: transparent; color: var(--rich-text); }
  .rich-product-link:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  .rich-product-table-scroll {
    max-width: 100%; overflow-x: auto; overscroll-behavior-x: contain;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md);
  }
  .rich-product-table-scroll:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  .rich-product-table { width: 100%; border-collapse: separate; border-spacing: 0; font-family: var(--rich-font-sans); font-size: var(--rich-fs-sm); }
  /* Product names and criteria stay readable sentence-case text; the repeated
     class outranks the publication theme's mono uppercase table headers. */
  .rich-products .rich-product-table.rich-product-table :is(th, td) {
    min-width: 9rem; padding: .6rem .75rem; border-bottom: 1px solid var(--rich-line); text-align: left; vertical-align: top;
    font: inherit; letter-spacing: normal; text-transform: none; white-space: normal; background: var(--rich-surface-raised);
  }
  .rich-product-table tbody tr:last-child > * { border-bottom: 0; }
  .rich-products .rich-product-table.rich-product-table thead th { font-weight: var(--rich-fw-semibold); }
  .rich-product-table thead th img { display: block; width: 100%; max-width: 7rem; aspect-ratio: 4 / 3; margin-bottom: .375rem; border-radius: var(--rich-radius-xs); object-fit: cover; }
  .rich-product-table thead th .rich-product-badge { display: inline-block; margin-top: .375rem; }
  .rich-products .rich-product-table.rich-product-table :is(th, td):first-child {
    position: sticky; left: 0; z-index: 1; min-width: 7.5rem; max-width: 9rem;
    background: var(--rich-surface-wash); color: var(--rich-text-secondary); font-weight: var(--rich-fw-semibold);
    box-shadow: 1px 0 0 var(--rich-line);
  }
  .rich-products .rich-product-table.rich-product-table .recommended {
    background: color-mix(in srgb, var(--rich-tone-success-accent) 12%, var(--rich-surface-raised));
  }
  .rich-product-table td > span { display: block; }
  .rich-product-table td .rich-product-score { display: inline-block; margin-bottom: .2rem; }
  .rich-product-note { margin-top: .2rem; color: var(--rich-muted); font-size: var(--rich-fs-xs); line-height: var(--rich-lh-normal); }
  .rich-product-empty { color: var(--rich-muted); }
  .sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
  @media (max-width: 640px) {
    .rich-products .rich-product-table.rich-product-table :is(th, td) { min-width: 8.5rem; }
    .rich-products .rich-product-table.rich-product-table :is(th, td):first-child { min-width: 6.5rem; max-width: 7rem; }
  }
</style>
