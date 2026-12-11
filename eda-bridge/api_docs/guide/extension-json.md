# Extension Configuration File (extension.json)

Source: https://prodocs.easyeda.com/en/api/guide/extension-json.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. Field reference: (summary, not verbatim). The two JSON code blocks were requested separately and are as returned by the tool.

Every extension needs `extension.json` in its root directory.

## Default template

```json
{
	"name": "your-extension-name",
	"uuid": "",
	"displayName": "填写你的扩展名称 / Your Extension Name",
	"description": "",
	"version": "1.0.0",
	"publisher": "",
	"engines": {
		"eda": "^3.2.0"
	},
	"license": "Apache-2.0",
	"repository": {
		"type": "extension-store",
		"url": ""
	},
	"categories": "Other",
	"keywords": [
		"Tool"
	],
	"images": {
		"logo": "./images/logo.png"
	},
	"homepage": "",
	"bugs": "",
	"activationEvents": {},
	"entry": "./dist/index",
	"dependentExtensions": {},
	"headerMenus": {
		"home": [
			{
				"id": "menuId1",
				"title": "Ext Menu",
				"menuItems": [
					{
						"id": "About",
						"title": "About...",
						"registerFn": "about"
					}
				]
			}
		],
		"sch": [
			{
				"id": "menuId2",
				"title": "Ext Menu",
				"menuItems": [
					{
						"id": "About",
						"title": "About...",
						"registerFn": "about"
					}
				]
			}
		],
		"pcb": [
			{
				"id": "menuId3",
				"title": "Ext Menu",
				"menuItems": [
					{
						"id": "About",
						"title": "About...",
						"registerFn": "about"
					}
				]
			}
		]
	}
}
```

## Field reference (summary, not verbatim)
- **name**: 5-30 characters, lowercase letters, digits, `_` or `-`.
- **uuid**: 32 characters, lowercase letters and digits only.
- **displayName / description / publisher**: free text.
- **version**: `major.minor.patch`.
- **engines.eda**: EasyEDA Pro version range the extension targets.
- **license**: open-source license (choosealicense.com suggested).
- **repository**: `type` (`extension-store`, `git`, `github`, ...) and `url`; marked "in progress".
- **categories**: one or more of `Schematic`, `Symbol`, `PCB`, `Footprint`, `Panel`, `Library`, `Project`, `Other`.
- **keywords**: array of strings.
- **images.logo**: 1:1 PNG/JPEG, >= 500x500 recommended; **images.banner** optional 64:27 JPEG.
- **homepage / bugs**: homepage and vulnerability-report URI.
- **activationEvents**: "Extension's activation event." Marked as in progress; no further detail.
- **entry**: "No modification is recommended, it is correctly defined within the SDK."
- **dependentExtensions**: dependencies by 32-character UUID or user-defined name; in progress.
- **headerMenus**: top menus registered at initialisation, per page type. `id` unique, `title` = label, `menuItems` up to two levels deep. `menuItems` and `registerFn` cannot coexist on one level. `registerFn` names a function exported (ES module export) from the extension's code: "The method here is associated with a method exported within the code of this extension".

## headerMenus page keys

```json
{
	"headerMenus": {
		"home": [], 
		"blank": [],
		"sch": [],
		"symbol": [],
		"pcb": [],
		"footprint": [],
		"pcbView": [],
		"panel": [],
		"panelView": []
	}
}
```
