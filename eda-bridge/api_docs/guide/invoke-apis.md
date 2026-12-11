# Invoke APIs

Source: https://prodocs.easyeda.com/en/api/guide/invoke-apis.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them.

## Calling the API
- All classes, enums, interfaces and type aliases are registered on a global `eda` object in each extension runtime. Each extension has its own `eda`; it is not shared between extensions.
- Instance names: `eda.` + lower-case class prefix + rest of the class name, e.g. `SYS_I18n` -> `eda.sys_I18n`, `SYS_ToastMessage` -> `eda.sys_ToastMessage`.
- Example: `eda.sys_ToastMessage.showMessage(eda.sys_I18n.text('Done'), ESYS_ToastMessageType.INFO);`
- A method can be assigned to a variable first (`const t = eda.sys_I18n.text;`) and called through it.

## Debugging
- Debug mode: add `cll=debug` to the editor URL (`https://pro.easyeda.com/editor?cll=debug`), then press F12 three times quickly to open DevTools.
- Desktop client: same F12 sequence, then in the console `window.location.href = 'https://client/editor?cll=debug';`
- Standalone scripts (run code without packaging an extension): V2 Settings -> Extensions -> Standalone Script; V3 Advanced -> Run Script.
  - Each run gets a fresh, throwaway `eda` object. APIs such as `SYS_IFrame` cannot be called from standalone scripts.
  - Saved scripts live in browser LocalStorage/IndexedDB; the page calls this insecure and advises backups.
