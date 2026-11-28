<script lang="ts">
  import File from 'lucide-svelte/icons/file';
  import FileArchive from 'lucide-svelte/icons/file-archive';
  import FileBraces from 'lucide-svelte/icons/file-braces';
  import FileCode from 'lucide-svelte/icons/file-code';
  import FileImage from 'lucide-svelte/icons/file-image';
  import FileMusic from 'lucide-svelte/icons/file-music';
  import FileSpreadsheet from 'lucide-svelte/icons/file-spreadsheet';
  import FileText from 'lucide-svelte/icons/file-text';
  import FileType from 'lucide-svelte/icons/file-type';
  import Film from 'lucide-svelte/icons/film';
  import Globe from 'lucide-svelte/icons/globe';
  import Newspaper from 'lucide-svelte/icons/newspaper';
  import Presentation from 'lucide-svelte/icons/presentation';
  import { apiUrl } from '$lib/config';
  import { fileKind, formatLabel, thumbnailPath, type FileKind, type LibraryItem } from '$lib/library';
  import DeliverableIcon from '../DeliverableIcon.svelte';

  let { item }: { item: Pick<LibraryItem, 'id' | 'kind' | 'format' | 'title' | 'size_bytes' | 'icon'> } = $props();
  const icons = {
    rich: Newspaper, markdown: FileText, text: FileText, pdf: FileType, image: FileImage, spreadsheet: FileSpreadsheet,
    json: FileBraces, code: FileCode, html: Globe, archive: FileArchive, audio: FileMusic, video: Film,
    presentation: Presentation, generic: File,
  } satisfies Record<FileKind, unknown>;
  const kind = $derived(fileKind(item));
  const Icon = $derived(icons[kind]);
  const path = $derived(thumbnailPath(item));
  let failed = $state<string | null>(null);
  let loaded = $state<string | null>(null);
</script>

<!-- Fixed square: the icon holds the space until the image arrives, so the list never shifts.
     A deliverable's own icon wins over the type icon and any thumbnail. -->
<span class="relative flex h-12 w-12 shrink-0 items-center justify-center overflow-hidden rounded-lg border border-control-border/70 bg-surface text-accent"
  data-testid="resource-thumb" data-kind={kind} title={formatLabel(item.format)}>
  {#if item.icon}
    <DeliverableIcon icon={item.icon} size="fill">
      {#snippet fallback()}<Icon size={20} aria-hidden="true" />{/snippet}
    </DeliverableIcon>
  {:else}
    <Icon size={20} aria-hidden="true" />
    {#if path && failed !== path}
      <img src={apiUrl(path)} alt="" loading="lazy" decoding="async" width="44" height="44"
        class={`absolute inset-0 h-full w-full object-cover transition-opacity ${loaded === path ? 'opacity-100' : 'opacity-0'}`}
        onload={() => { loaded = path; }} onerror={() => { failed = path; }} data-testid="resource-thumb-image" />
    {/if}
  {/if}
</span>
