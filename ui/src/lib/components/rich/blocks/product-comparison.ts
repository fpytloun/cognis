import { safeImageUrl, safeUrl, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
import type { LightboxImage } from '../lightbox';

export type CriterionKind = 'rating' | 'text' | 'price';

export interface ProductCriterion {
  key: string;
  label: string;
  kind: CriterionKind;
  max: number;
}

export interface ProductPrice {
  from: number;
  to?: number;
  currency: string;
  note?: string;
}

export interface ProductValue {
  score?: number;
  label?: string;
  note?: string;
}

export interface Product {
  id: string;
  title: string;
  brand: string;
  images: LightboxImage[];
  price: ProductPrice | null;
  href: string;
  shop: string;
  recommended: boolean;
  badge: string;
  summary: string;
  values: Record<string, ProductValue>;
  pros: string[];
  cons: string[];
}

const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const text = (value: unknown): string => typeof value === 'string' ? value.trim() : '';
const finite = (value: unknown): number | undefined =>
  typeof value === 'number' && Number.isFinite(value) ? value : undefined;
const strings = (value: unknown): string[] => Array.isArray(value) ? value.map(text).filter(Boolean) : [];

export function productCriteria(block: RichBlock): ProductCriterion[] {
  return (Array.isArray(block.criteria) ? block.criteria : []).map(record).flatMap((item) => {
    const key = text(item.key);
    if (!key) return [];
    const kind = item.kind === 'rating' || item.kind === 'price' ? item.kind : 'text';
    return [{ key, label: text(item.label) || key, kind, max: finite(item.max) ?? 5 }];
  });
}

/** Resolve a published product photo; the validator stores only authorized media keys. */
function productImage(media: unknown, mediaUrlFor: RichMediaUrlFor, title: string): LightboxImage | null {
  const item = record(media);
  const key = text(item.key);
  const src = key ? safeImageUrl(mediaUrlFor(key)) : '';
  if (!src) return null;
  return {
    src,
    alt: text(item.alt) || title,
    caption: title,
    credit: text(item.credit) || undefined,
    sourceUrl: safeUrl(item.source_url) || undefined,
  };
}

function hostOf(href: string): string {
  try { return new URL(href).hostname.replace(/^www\./, ''); } catch { return ''; }
}

export function productsOf(block: RichBlock, mediaUrlFor: RichMediaUrlFor): Product[] {
  return (Array.isArray(block.products) ? block.products : []).map(record).map((item, index) => {
    const title = text(item.title) || `#${index + 1}`;
    const price = record(item.price);
    const href = safeUrl(item.href);
    const values: Record<string, ProductValue> = {};
    for (const [key, raw] of Object.entries(record(item.values))) {
      values[key] = typeof raw === 'string'
        ? { label: raw.trim() }
        : { score: finite(record(raw).score), label: text(record(raw).label) || undefined, note: text(record(raw).note) || undefined };
    }
    return {
      id: text(item.id) || String(index),
      title,
      brand: text(item.brand),
      images: (Array.isArray(item.media) ? item.media : [])
        .map((media) => productImage(media, mediaUrlFor, title))
        .filter((image): image is LightboxImage => image !== null),
      price: finite(price.from) !== undefined && text(price.currency)
        ? { from: price.from as number, to: finite(price.to), currency: text(price.currency), note: text(price.note) || undefined }
        : null,
      href,
      shop: text(item.shop) || (href ? hostOf(href) : ''),
      recommended: item.recommended === true,
      badge: text(item.badge),
      summary: text(item.summary),
      values,
      pros: strings(item.pros),
      cons: strings(item.cons),
    };
  });
}

/** Locale-aware price text: `8 491–11 090 Kč` for cs-CZ, `CZK 8,491–11,090` for en-US. */
export function formatPrice(price: ProductPrice, locale?: string): string {
  const whole = Number.isInteger(price.from) && (price.to === undefined || Number.isInteger(price.to));
  const format = new Intl.NumberFormat(locale || undefined, {
    style: 'currency', currency: price.currency, maximumFractionDigits: whole ? 0 : 2,
  });
  return price.to !== undefined && price.to !== price.from ? format.formatRange(price.from, price.to) : format.format(price.from);
}
