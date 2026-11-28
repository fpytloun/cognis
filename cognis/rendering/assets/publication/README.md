# Viewer font provenance

- Archivo: `ofl/archivo/Archivo[wdth,wght].ttf` (version 2.001), SHA-256
  `0e094a7d3c7c4c25cf1310c4b30014f1dae9332220b1c2c88f4fa996f0b05053`.
- JetBrains Mono: `ofl/jetbrainsmono/JetBrainsMono[wght].ttf` (version 2.211),
  SHA-256 `48715a42ec242c21e9f02692891e147d022299a52e48d5e413e1a942193ffeda`.

Both come from `github.com/google/fonts` at commit
`06bfe0d62a98375cb09c942fa18e68bd32cff057`, the same font versions that
`@fontsource-variable/archivo@5.3.0` and `@fontsource-variable/jetbrains-mono@5.3.0`
ship split by script. Both are SIL Open Font License 1.1. The adjacent OFL
files retain the upstream copyright and license. These are the families used
by the approved reference. No font is fetched at runtime from a third party.

One file per family covers Latin, Latin Extended-A and Romanian comma-below
letters, so Czech, Slovak, Polish, Hungarian, Romanian and similar text never
falls back to another font in any weight. Built with FontTools 4.60.1 and Brotli:

```sh
fonttools varLib.instancer 'Archivo[wdth,wght].ttf' wdth=100 wght=400:600 -o archivo.ttf
fonttools varLib.instancer 'JetBrainsMono[wght].ttf' wght=500 -o jetbrains-mono.ttf
RANGES='U+0000-017F,U+0218-021B,U+2000-206F,U+20AC,U+2122,U+2190-2199'
pyftsubset archivo.ttf --unicodes="$RANGES" --flavor=woff2 --output-file=archivo.woff2
pyftsubset jetbrains-mono.ttf --unicodes="$RANGES" --flavor=woff2 --no-hinting \
  --layout-features='' --output-file=jetbrains-mono.woff2
```

Archivo retains weights 400–600 and its default layout features. JetBrains
Mono is a static weight 500 without programming ligatures or hinting. Other
scripts use the declared system fallbacks.
These controller-package copies match `ui/src/lib/components/rich/fonts/`.
Update both copies together when updating the publication fonts. PDF rendering
loads only the two exact `cognis-asset:` names through the restricted fetcher;
it never reads an authored file path or fetches a remote font.
