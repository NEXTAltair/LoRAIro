A text button — bordered by default, accent-filled `primary` for the one main action per view, paper-shade `secondary` for supporting actions beside it, transparent `ghost` for toolbar actions.

```jsx
<Button variant="primary">検索</Button>
<Button variant="secondary">検証</Button>
<Button>クリア</Button>
<Button size="small" variant="secondary">再読込</Button>
<Button size="small" variant="ghost">サムネイル ▾</Button>
<Button variant="primary" disabled>RUN PIPELINE ▶</Button>
```

Variants: `default` · `primary` · `secondary` · `ghost`. Sizes: `base` (4×12) · `small` (3×10, 11px). Hover tints border + text to accent (default), darkens (primary), fills `--line` (secondary), or shows a paper-shade fill (ghost). Focus: primary switches the border to ink, secondary/default to accent. `primary` and `secondary` are semibold and map 1:1 to the Qt `DsButton(kind="primary"|"secondary", size="base"|"small")` part. Use exactly one `primary` per screen.
