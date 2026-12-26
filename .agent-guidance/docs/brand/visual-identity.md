# Build with the dogesec brand

1. Identify which brand owns the surface. Use the dogesec identity for company work and the product identity for a named product. Use the exact display names from [brand.json](https://xn--8k8h.dogesec.com/brand.json).
2. Import [tokens.css](https://xn--8k8h.dogesec.com/tokens.css) locally or map its values into the conventions of your repository. Use the matching accent, apply Doge Sans where the existing surface uses branded typography, and retain a system sans-serif fallback.
3. Choose a supplied logo for the background and space available. Use the square dogesec mark for avatars and other square placements. Use the rectangular lockup when the name needs to be legible. Scale proportionally and preserve the supplied colours. The catalogue lists each product’s logo sources and editable assets. Obstracts uses the light or dark lockup for wordmark placements and the square graph mark for browser tabs, Apple touch icons and installed apps.
4. Read [voice and copy](voice.md) before writing. Reuse the product positioning and CTA from the catalogue when applicable. Write for security practitioners in direct, technically precise language. Explain why a task matters and demonstrate it with concrete examples. Use the [editorial guide](editorial.md) for research posts and tutorials.
5. Check contrast on the actual foreground and background, including links, focus and interactive states. Treat identity accents as palette values and verify the text colour paired with them. Check logo legibility and layout at narrow and wide widths.
6. Copy assets into production builds from a pinned release of the brand kit. Record the source when vendoring. Include attribution and review the [asset license](https://xn--8k8h.dogesec.com/LICENSE) before redistribution. Check the font source terms before redistributing it outside dogesec.

Use repository guidance for implementation details and claims about current product behavior. The catalogue records the existing website values and their sources. Component styles, layout and app-specific semantic colours stay with the relevant codebase.

## Product lockups

The brand book uses the white-lettering lockups on product-coloured panels. Use the dark-lettering lockups on light surfaces. Both versions share the same product icon. Use the supplied lockups at a common height when displaying products together. The SVGs share a 124-unit canvas height, a fixed icon column, a common wordmark size and an aligned dogesec endorsement. Let the width follow the name. The Cyber Threat Exchange wordmark uses tighter spacing to stay on one line. Fit each icon proportionally in the shared column to preserve its shape.

## Product email headers

In Customer.io and all other product emails, place the white-lettering logo on a solid band of the product’s accent colour. Fill the entire header cell, including the padding. A coloured border leaves the white lettering invisible on white.

| Product | Header background |
| --- | --- |
| Obstracts | `#fb8521` |
| Stixify | `#00a154` |
| Cyber Threat Exchange | `#e21d6f` |
| Vulmatch | `#52057b` |
| CTI Butler | `#0073ec` |
| SIEM Rules | `#e95a45` |

Use the matching product’s `logo.path` PNG and `accent` from [brand.json](https://xn--8k8h.dogesec.com/brand.json). The `-dark.png` file has white lettering. Set both `bgcolor` and inline `background-color` on the table cell containing the logo. Keep the message body separate.

Check the icon, product name and dogesec endorsement at actual size in light and dark modes. Review desktop and mobile previews, including inherited layouts and duplicated emails. If any lettering disappears, correct the background or logo before sending.
