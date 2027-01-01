# Build with the dogesec brand

1. Identify which brand owns the surface. Use the dogesec identity for company work and the product identity for a named product. Use the exact display names from [brand.json](https://xn--8k8h.dogesec.com/brand.json).
2. Import [tokens.css](https://xn--8k8h.dogesec.com/tokens.css) locally or map its values into the conventions of your repository. Use the matching accent, apply Doge Sans where the existing surface uses branded typography, and retain a system sans-serif fallback.
3. Choose a supplied logo for the background and space available. Use the square dogesec mark for avatars and other square placements. Use the rectangular lockup when the name needs to be legible. Scale proportionally and preserve the supplied colours. The catalogue lists each product’s logo sources and editable assets. Obstracts uses the light or dark lockup for wordmark placements and the square graph mark for browser tabs, Apple touch icons and installed apps.
4. Read [voice and copy](voice.md) before writing. Reuse the product positioning and CTA from the catalogue when applicable. Write for security practitioners in direct, technically precise language. Explain why a task matters and demonstrate it with concrete examples. Use the [editorial guide](editorial.md) for research posts and tutorials.
5. Check contrast on the actual foreground and background, including links, focus and interactive states. Treat identity accents as palette values and verify the text colour paired with them. Check logo legibility and layout at narrow and wide widths.
6. Copy assets into production builds from a pinned release of the brand kit. Record the source when vendoring. Include attribution and review the [asset license](https://xn--8k8h.dogesec.com/LICENSE) before redistribution. Check the font source terms before redistributing it outside dogesec.

Use repository guidance for implementation details and claims about current product behavior. The catalogue records the existing website values and their sources. Component styles, layout and app-specific semantic colours stay with the relevant codebase.

## Product website template

The public www sites in `obstracts-website`, `stixify-website`, `vulmatch-website`, `ctibutler-website` and `siemrules-website` must use the same template. Each repository holds its own copy. Keep shared markup, styles, breakpoints and interactions in sync across all five. Product names, logos, accent colours, copy, links, feature content and media can differ. Document any explicitly approved layout exception here with its scope and reason.

On the homepage, keep the heading, supporting copy and actions together in `.homepage-hero-grid`, followed by `.homepage-hero-preview`. Use the same feature rows and closing call to action across sites.

- At 768 CSS pixels and above, put the copy and primary action beside the inline preview. Hide the separate **Watch demo** link once the player appears. Respect reduced motion.
- Below 768 CSS pixels, stack the copy and actions above a still image. Keep **Watch demo** available and load the video only on request. Restore the correct layout and media when resizing in either direction.

Use the same header, navigation, footer and 404 page everywhere. Keep the product logo, asset version and accent in `_data/brand.yml`. Product explainers and guides use the resource layout. Display a hero image only when the page supplies one. Pricing uses shared cards, billing controls and a mobile plan picker. Preserve each product’s prices, billing intervals, plan features and signup destinations. The AI Agents template shows only supported integrations. SIEM Rules uses its registration form and invitation link.

Each website runs **Product website parity** on pull requests and pushes to main.

1. Run `python3 .github/site_parity.py /path/to/ctibutler-website` against the CTI Butler revision pinned in `.github/workflows/site-parity.yml`. This compares the shared layouts, components, styles, homepage structure, video and pricing scripts.
2. Run `bundle exec jekyll build` and `node .github/rendered_parity.cjs` with Chrome and playwright-core as configured in the workflow. This checks the built pages at 320, 390, 767, 768 and 1280 CSS pixels. Extend the test when adding a page type.
3. For shared changes, test all five against the proposed reference. Update all five pins together and keep the reference commit reachable from CTI Butler main.

Compare the latest versions of all five sites before changing the template. Coordinate shared changes across the repositories and update the automated parity check with intentional template changes. Before merging, run the check and test local builds at phone and desktop widths, including 767 and 768 CSS pixels. Verify navigation, primary links, demo playback, keyboard focus and mobile network requests. After an authorised release, verify the deployed pages against the same layout.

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
