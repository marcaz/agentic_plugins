# Getting and Using Extensions (user guide)

Source: https://prodocs.easyeda.com/en/api/user-guide/using-extension.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them.

- Official marketplace: jlcext.com.
- **Install, V3:** Advanced -> Extension Manager; search and install online, or **Import** a local extension file. In **Installed**, click an extension to set enabled state and permissions. If **Show in top menu** is unchecked, its menu appears under **Advanced**.
- **Install, V2:** Settings -> Extensions -> Extension Manager... -> **Import Extension**, choose the `.eext`.
- Enabled extensions show their menu in the top menu bar.
- **External Interaction permission:** the page says "Some extensions involve external interactions, such as network access."; such extensions need **External Interactions** turned on to work. The page gives no more detail. The .d.ts lists which APIs need it (see INDEX.md, Guide section).
