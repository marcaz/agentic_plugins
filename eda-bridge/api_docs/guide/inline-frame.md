# Inline Frame (IFrame) support

Source: https://prodocs.easyeda.com/en/api/guide/inline-frame.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them.

- Put the extension's HTML/CSS/JS in the extension's `/iframe/` directory and open it with `SYS_IFrame.openIFrame()` giving the HTML path and window size:

```typescript
// This example loads the index.html file in the /iframe/ directory with a window of 500px in height and width
eda.sys_IFrame.openIFrame('/iframe/index.html', 500, 500);
```

- Files may live outside `/iframe/`; the folder is a recommendation.
- `htmlFileName` is relative to the extension package root and may start with `/` or with `iframe/`.
- The API reads the given HTML file and its directly referenced files, but does not recursively resolve further references.
- To open several IFrame windows from one extension, give each its own ID.
