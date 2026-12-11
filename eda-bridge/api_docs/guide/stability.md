# Interface Stabilization

Source: https://prodocs.easyeda.com/en/api/guide/stability.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them.

- API versions are `major.minor.patch`. Major: may need extension code changes (removing deprecated methods, behaviour changes); extensions are not upgraded to a new major automatically; deprecated methods are kept working as long as possible. Minor: new APIs and fixes, available automatically in the latest EasyEDA. Patch: urgent fixes, minimal API changes, docs; TypeScript types may change (typically renames) without breaking released extensions.
- Development-phase APIs are only available when the extension is set to a development version; they are marked in the docs. (The page as returned does not map this to the `@beta` / `@alpha` TSDoc tags.)
