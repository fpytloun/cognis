<script lang="ts">
  import X from 'lucide-svelte/icons/x';
  import Button from '$lib/components/ui/Button.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import Select from '$lib/components/ui/Select.svelte';
  import {
    BYTE_UNITS, DURATION_UNITS, FIELDS, fieldSpec, newLeaf, operatorsFor, supportsCaseFolding,
    type EditorLeaf, type LeafOperator,
  } from '$lib/library-rules';

  /** One condition of a lifecycle rule: field, comparison and value. */
  let { leaf, instance = false, onchange, onremove }: {
    leaf: EditorLeaf;
    instance?: boolean;
    onchange: (leaf: EditorLeaf) => void;
    onremove: () => void;
  } = $props();

  const spec = $derived(fieldSpec(leaf.field));
  const fields = $derived(FIELDS.filter((item) => instance || !item.instanceOnly).map((item) => ({ value: item.field, label: item.label })));
  const operators = $derived(operatorsFor(leaf.field));
  const valued = $derived(leaf.op !== 'exists' && leaf.op !== 'missing');
  const listId = $derived(`condition-values-${leaf.id}`);

  function update(changes: Partial<EditorLeaf>): void {
    onchange({ ...leaf, ...changes });
  }
  function changeField(field: string): void {
    const fresh = newLeaf(field);
    onchange({ ...fresh, id: leaf.id, negate: leaf.negate });
  }
</script>

<div class="flex flex-wrap items-center gap-2" data-testid="rule-condition">
  <label class="inline-flex min-h-[40px] items-center gap-1.5 text-xs text-secondary md:min-h-[30px]">
    <input type="checkbox" checked={leaf.negate} onchange={(event) => update({ negate: event.currentTarget.checked })} />
    Not
  </label>
  <Select label="Field" value={leaf.field} options={fields} onchange={changeField} />
  {#if leaf.field === 'label'}
    <Input class="w-32" aria-label="Label name" placeholder="Label name" value={leaf.labelKey}
      oninput={(event) => update({ labelKey: event.currentTarget.value })} />
  {/if}
  <Select label="Comparison" value={leaf.op} options={operators} onchange={(op: LeafOperator) => update({ op })} />
  {#if valued}
    {#if spec?.type === 'flag'}
      <Select label="Value" value={leaf.text} options={[{ value: 'true', label: 'yes' }, { value: 'false', label: 'no' }]}
        onchange={(text) => update({ text })} />
    {:else if spec?.type === 'age'}
      <Input class="w-24" type="number" min="1" aria-label="Amount" value={leaf.text}
        oninput={(event) => update({ text: event.currentTarget.value })} />
      <Select label="Unit" value={leaf.unit} options={DURATION_UNITS} onchange={(unit) => update({ unit })} />
      {#if leaf.op === 'older_than'}<span class="text-xs text-secondary">ago</span>{/if}
    {:else if spec?.type === 'number' || spec?.type === 'bytes'}
      <Input class="w-24" type="number" min="0" step="any" aria-label={leaf.op === 'between' ? 'From' : 'Amount'} value={leaf.text}
        oninput={(event) => update({ text: event.currentTarget.value })} />
      {#if leaf.op === 'between'}
        <span class="text-xs text-secondary">and</span>
        <Input class="w-24" type="number" min="0" step="any" aria-label="To" value={leaf.text2}
          oninput={(event) => update({ text2: event.currentTarget.value })} />
      {/if}
      {#if spec.type === 'bytes'}
        <Select label="Unit" value={leaf.unit} options={BYTE_UNITS} onchange={(unit) => update({ unit })} />
      {/if}
    {:else}
      <Input class="min-w-0 flex-1 basis-40" aria-label="Value" value={leaf.text} list={spec?.suggestions ? listId : undefined}
        placeholder={leaf.op === 'in' || leaf.op === 'not_in' ? 'Values, separated by commas' : leaf.op === 'glob' ? 'Pattern, for example image/*' : (spec?.hint ?? '')}
        oninput={(event) => update({ text: event.currentTarget.value })} />
      {#if spec?.suggestions}
        <datalist id={listId}>{#each spec.suggestions as suggestion (suggestion)}<option value={suggestion}></option>{/each}</datalist>
      {/if}
    {/if}
  {/if}
  {#if supportsCaseFolding(leaf.field, leaf.op)}
    <label class="inline-flex min-h-[40px] items-center gap-1.5 text-xs text-secondary md:min-h-[30px]">
      <input type="checkbox" checked={leaf.caseInsensitive} onchange={(event) => update({ caseInsensitive: event.currentTarget.checked })} />
      Ignore case
    </label>
  {/if}
  <Button variant="ghost" size="icon" aria-label="Remove condition" onclick={onremove}><X size={16} aria-hidden="true" /></Button>
</div>
