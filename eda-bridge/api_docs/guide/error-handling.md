# Error Handling

Source: https://prodocs.easyeda.com/en/api/guide/error-handling.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. Prose: (summary, not verbatim). Code blocks and headings as returned by the tool.

## Disable extensions and scripting globally
If an extension breaks the editor so that it cannot be removed normally (e.g. corrupted top menu, uninstall error), open the editor with `safetyMode=true`:

```diff
    - https://pro.easyeda.com/editor
    + https://pro.easyeda.com/editor?safetyMode=true
```

Add `cll=debug` as well for debug mode:

```diff
    - https://pro.easyeda.com/editor?safetyMode=true
    + https://pro.easyeda.com/editor?safetyMode=true&cll=debug
```

## Remove all extensions globally (DANGEROUS)
Removes all installed extensions and standalone scripts, unrecoverably. Only for an extension that cannot be removed any other way.

```diff
    - https://pro.easyeda.com/editor
    + https://pro.easyeda.com/editor?DANGEROUS_OPERATION_DeleteExtensionStorage=true
```
