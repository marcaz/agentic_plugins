# How to Get Started

Source: https://prodocs.easyeda.com/en/api/guide/how-to-start.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them. The page is ~105k characters; it was read in two parts and a targeted third query.

## Overview
- Each extension is an independent JavaScript script identified by a UUID. The page says "all extensions are independent JavaScript scripts running under their own scope chains."
- The UUID comes from the Extension Store, or from the `uuid` field in `extension.json`; failing both, `name` is used (which can change).
- Extensions run locally on the client; DOM access, external requests and local file access are restricted and go through predefined API interfaces.

## Prerequisites
- VS Code, Git, Node.js >= 20.5.0. Avoid spaces and non-ASCII characters in the project path.

## Getting the SDK
- `npx github:easyeda/easyeda-api-sdk my-extension`, or `git clone --depth=1` of the SDK repository.
- Recommended VS Code extensions: Code Spell Checker, ESLint, EditorConfig.

## Project structure (as listed on the page)

```
.husky              Auto Script Directory
.vscode             VS Code Configuration File Directory
  extensions.json   Recommended Extensions
  settings.json     Extension Configuration
build               Extension Pack Compilation Directory
  dist              Extension Pack Compilation Result Directory
  packaged.ts       Compile Scripts
config              ESBuild Configuration Directory
dist                Compilation Results Directory
iframe              IFrame Inline Frame Directory
images              Extension Preview Image Directory
  banner.png        Extension Banner Image
  logo.png          Extension Logo Image
locales             Extended Multilingual Directory
  en.json           English Language Translation File
  zh-Hans.json      Simplified Chinese Language Translation File
node_modules        NPM Dependency Module Directory
src                 Extension's Main Source Code Directory
.edaignore          EDA Ignore File Configuration
.editorconfig       Editor Base Format Configuration
.eslintrc.js        ESLint Automatic Code Constraint Configuration
.gitattributes      Git Attribute Configuration
.gitignore          Git Ignores File Configuration
.prettierignore     Prettier Ignores File Configuration
.prettierrc.js      Prettier Auto Format Configuration
LICENSE             Open Source License
README.md           Project Introduction
extension.json      EasyEDA Professional Extension Configuration
package.json        NPM Package Configuration
package-lock.json   NPM Package Dependency Locking Configuration
tsconfig.json       TypeScript Compilation Configuration
```

## extension.json
- Fields to edit: `name` (lowercase letters, digits, hyphens, 5-30 characters), `displayName` (may be Chinese), `description`, `publisher`, `license` (choosealicense.com suggested). The template is in [extension-json.md](extension-json.md).

## Environment setup

```shell
npm install
```

On Windows, if scripts are blocked, the page suggests (in an elevated PowerShell, with a security warning):

```powershell
Set-ExecutionPolicy RemoteSigned
```

## Code
- Entry file is `/src/index.ts`; TypeScript with `@jlceda/pro-api-types` is recommended. It can be renamed to `/src/index.js` with non-JS syntax removed.
- The page does not show the contents of `src/index.ts` and says nothing about an `activate()` function, when activation runs, or in which context menu functions run.

## Version, build, package
- Bump `version` (semver) in `extension.json` before each build, then:

```shell
npm run build
```

- Output (the `.eext` package) goes to `/build/dist/`. `.edaignore` (gitignore syntax) excludes files from the package.

## Import
- Import the `.eext` from `/build/dist/` in the Extension Manager: V2 Settings -> Extensions -> Extension Manager... -> Import Extensions; V3 Advanced -> Extension Manager... -> Import.
