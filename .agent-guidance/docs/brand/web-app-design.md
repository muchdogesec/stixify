# Web app design

Use the [brand kit](https://xn--8k8h.dogesec.com/#web-apps) for published
patterns and the [visual identity guide](visual-identity.md) for brand assets.
The catalogue is a reference for people and agents. Runtime components stay in
their owning frontend repositories until a shared frontend package is warranted.
`web_commons` provides backend services.

Check the full logo against its rendered background in every theme. Use dark lettering on light app surfaces. For emails sent by the app, follow the [product email header rules](visual-identity.md#product-email-headers).

## Design structure

1. **Foundations.** Use the kit’s product logo, accent and typography tokens.
   Map them into the app theme. Keep foreground, surface, border, focus and
   status colours semantic so each product theme can meet contrast requirements.
2. **App shell.** Use a product-coloured top bar with the approved white
   lockup. Keep the dark lockup for light surfaces. Navigation, account controls,
   and mobile layout should follow the shared shell pattern as it develops.
3. **Components.** Define common roles and states for buttons, fields, filters,
   tables, pagination, alerts and dialogs. Preserve keyboard access, focus,
   status announcements and clear recovery actions.
4. **Product workflows.** Keep domain-specific navigation, labels and data
   views in the owning app. Reuse shared components inside them.

## Capture app design changes

- In an app PR that changes design, record the pattern ID (or propose one),
  what changed, why, the affected states and surfaces, and a screenshot or
  preview. Link the implementation PR and identify another product that could
  use it when applicable.
- When the change affects a shared pattern, include or link a matching
  `media_kit` PR updating `web-apps.json`. Publish a portable example or
  contract using synthetic data. Keep internal screenshots, implementation
  notes and review discussion in the app PR or this repository.
- Start new patterns as **Draft**. Promote them to **Standard** after design
  review and validation in at least two products. Check narrow and wide
  layouts, keyboard and focus behavior, contrast on each relevant product
  theme, and any loading, empty and error states.
- When a standard changes, record the rollout in the linked PRs. Each
  consuming app can adopt it independently. Use the app’s published
  `/brand-kit.json` to check its pinned brand asset version.

## Starting points in the apps

- Product navbars already exist in all six frontends. Their folders vary
  between `src/layout/dashboard/` and `src/layout/pages/dashboard/`.
- The MUI loading button is present at `src/components/loading_button/`.
  Start with its pending and disabled behavior, then check accessible naming.
- Obstracts, Stixify and Cyber Threat Exchange have cursor pagination under
  `src/components/cursor_pagination/`. Validate both availability and loading
  semantics before standardising controls.
