# easyeda-api-sdk

Source: https://prodocs.easyeda.com/en/api/guide/ancillary-projects/easyeda-api-sdk.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them.

```shell
git clone --depth=1 https://github.com/easyeda/easyeda-api-sdk.git
```

```shell
npm install
```

- Rename the folder, edit `name`, `displayName`, `description`, `publisher` in `extension.json`, write code against the API reference.

```shell
npm run build
```

- The package is written to `./build/dist/`; install it from there. The page does not describe the `.eext` format.
- License Apache-2.0; use of the 嘉立创EDA / EasyEDA trademarks is limited to the function description and open-source release title.
