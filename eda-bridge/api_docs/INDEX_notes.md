## Answers to known open questions

Checked against `raw/index.d.ts` (@jlceda/pro-api-types 0.4.30) on 2026-12-04. Quotes are the original text, followed by a gloss.

### Units

| Question | Answer | Source |
|---|---|---|
| PCB coordinates | mil, in the **data origin** frame (not the canvas origin shown in the editor) | `DMT_EditorControl` remarks (line 869 and others): "在原理图、符号画布坐标单位跨度为 0.01inch，在 PCB、封装画布坐标单位跨度为 mil" [schematic/symbol canvas unit span 0.01 inch; PCB/footprint canvas unit span mil]. `PCB_Document.getCanvasOrigin` (line 8207): "此处的单位为数据层面单位，在跨度上等同于画布层面的 mil" [data-level unit, equal in span to a canvas mil]. `PCB_Document.convertDataOriginToCanvasOrigin`: "嘉立创 EDA 前端显示的坐标均为画布原点；嘉立创 EDA API 使用的均为数据原点" [the UI shows canvas-origin coordinates; the API always uses the data origin]. |
| Footprint-local coordinates | mil, origin at the footprint anchor | line 5322: "坐标为封装自身坐标系，单位为 mil，原点位于封装锚点" |
| Schematic coordinates | 10 mil (= 0.01 inch) | line 6847: "坐标单位为 **10 mil**" |
| Pour fill (`IPCB_PrimitivePoured.getState_PourFills()`) coordinates | **Not stated** for pour fills specifically. Each fill is `IPCB_PrimitivePouredPourFill { path: IPCB_ComplexPolygon; lineWidth: number; fill: boolean; id: string }`; by the general PCB rule above they would be mil in the data frame, but the source does not say so explicitly. | line 18136 |
| Examples | line widths are written as mil: example comment "线宽 10mil" for `pcb_PrimitiveRegion.create(..., 10, false)` | ns/PCB_PrimitiveRegion.md |

### Signatures (verbatim)

```ts
// eda.pcb_PrimitiveRegion   (all @beta)
public create(layer: TPCB_LayersOfRegion, complexPolygon: IPCB_Polygon, ruleType?: Array<EPCB_PrimitiveRegionRuleType>, regionName?: string, lineWidth?: number, primitiveLock?: boolean): Promise<IPCB_PrimitiveRegion | undefined>;
public modify(primitiveId: string | IPCB_PrimitiveRegion, property: { layer?: TPCB_LayersOfRegion; complexPolygon?: IPCB_Polygon; ruleType?: Array<EPCB_PrimitiveRegionRuleType>; regionName?: string; lineWidth?: number; primitiveLock?: boolean }): Promise<IPCB_PrimitiveRegion | undefined>;

// eda.pcb_MathPolygon (not beta)
public createPolygon(polygon: TPCB_PolygonSourceArray): IPCB_Polygon | undefined;   // undefined = invalid data
// polygon syntax (doc of TPCB_PolygonSourceArray): modes L, ARC, CARC, C (cubic Bezier), R ("R x y width height rot round", x/y = top-left), CIRCLE ("CIRCLE cx cy radius")
// e.g. eda.pcb_MathPolygon.createPolygon(['R', x, y, 500, 300, 0, 0])

// eda.pcb_PrimitiveComponent (@beta) -- modify DOES take layer, x, y, rotation
public modify(primitiveId: string | IPCB_PrimitiveComponent, property: { layer?: TPCB_LayersOfComponent; x?: number; y?: number; rotation?: number; primitiveLock?: boolean; addIntoBom?: boolean; designator?: string | null; name?: string | null; uniqueId?: string | null; manufacturer?: string | null; manufacturerId?: string | null; supplier?: string | null; supplierId?: string | null; otherProperty?: Record<string, any> }): Promise<IPCB_PrimitiveComponent | undefined>;
// TPCB_LayersOfComponent = EPCB_LayerId.TOP | EPCB_LayerId.BOTTOM

// eda.pcb_PrimitiveLine (create: not beta; modify: @beta)
public create(net: string, layer: TPCB_LayersOfLine, startX: number, startY: number, endX: number, endY: number, lineWidth?: number, primitiveLock?: boolean): Promise<IPCB_PrimitiveLine | undefined>;
public modify(primitiveId: string | IPCB_PrimitiveLine, property: { net?: string; layer?: TPCB_LayersOfLine; startX?: number; startY?: number; endX?: number; endY?: number; lineWidth?: number; primitiveLock?: boolean }): Promise<IPCB_PrimitiveLine | undefined>;
// create remarks: board outline (BOARD_OUTLINE = 11) must use Polyline; a track crossing existing primitives is split natively
// ("如调用 200 次可能得到 202 段" [200 calls may give 202 segments]).

// eda.pcb_PrimitiveVia (create: not beta; modify: @beta)
public create(net: string, x: number, y: number, holeDiameter: number, diameter: number, viaType?: EPCB_PrimitiveViaType, designRuleBlindViaName?: string | null, solderMaskExpansion?: IPCB_PrimitiveSolderMaskAndPasteMaskExpansion | null, primitiveLock?: boolean): Promise<IPCB_PrimitiveVia | undefined>;
public modify(primitiveId: string | IPCB_PrimitiveVia, property: { net?: string; x?: number; y?: number; holeDiameter?: number; diameter?: number; viaType?: EPCB_PrimitiveViaType; designRuleBlindViaName?: string | null; solderMaskExpansion?: IPCB_PrimitiveSolderMaskAndPasteMaskExpansion | null; primitiveLock?: boolean }): Promise<IPCB_PrimitiveVia | undefined>;

// eda.pcb_Drc (@beta), two overloads
public check(strict: boolean, userInterface: boolean, includeVerboseError: false): Promise<boolean>;
public check(strict: boolean, userInterface: boolean, includeVerboseError: true): Promise<Array<any>>;
// newer, structured: checkDetailed(options?: IPCB_DrcCheckDetailedOptions): Promise<IPCB_DrcResult>  (ADD since EDA v4.1.93)
//                    getDrcResult(): Promise<IPCB_DrcResult>  -- last result, no re-check

// IPCB_PrimitivePour instance method (@beta)
public rebuildCopperRegion(): Promise<IPCB_PrimitivePoured | undefined>;

// eda.pcb_PrimitivePour (@beta)
public getAll(net?: string, layer?: TPCB_LayersOfCopper, primitiveLock?: boolean): Promise<Array<IPCB_PrimitivePour>>;
```

`pcb_Drc.check` arguments:
- `strict` - "是否严格检查，当前 PCB 统一为严格检查模式" [whether strict; PCB currently always uses strict mode]
- `userInterface` - "是否显示 UI（呼出底部 DRC 窗口）" [show UI: opens the bottom DRC panel]
- `includeVerboseError` - "是否在返回值中包含详细错误信息，如若为 `true`，则返回值将始终为数组" [include detailed errors; if true the return value is always an array]
- Remarks: "`includeVerboseError=true` 时返回 **分组树**，顶层数组长度是错误 **类别数** 而非错误总数" [returns a grouped tree; top-level length = number of error categories, not number of errors]; "`includeVerboseError=false` 直接返回门禁布尔值（非交互执行方式：`check(strict, false, false)`）" [returns a pass/fail boolean; non-interactive form is `check(strict, false, false)`].

`rebuildCopperRegion` returns: "覆铜填充图元，如若未重建出覆铜填充图元则返回 `undefined`；返回值可能包含 **多个 Pour** 的填充，请以 getState_PourPrimitiveId 归属，不要假设 `primitiveId` 在本次调用内唯一" [the fill primitive, or undefined; may contain fills of several pours, attribute by getState_PourPrimitiveId; do not assume primitiveId is unique within the call].

### Layer ids and region rule types

| Name | Value |
|---|---|
| `EPCB_LayerId.TOP` | 1 |
| `EPCB_LayerId.BOTTOM` | 2 |
| `EPCB_LayerId.TOP_SILKSCREEN` / `BOTTOM_SILKSCREEN` | 3 / 4 |
| `EPCB_LayerId.TOP_SOLDER_MASK` / `BOTTOM_SOLDER_MASK` | 5 / 6 |
| `EPCB_LayerId.BOARD_OUTLINE` | 11 |
| `EPCB_LayerId.MULTI` | 12 |
| `EPCB_LayerId.INNER_1` ... `INNER_30` | 15 ... 44 (confirmed: Inner1 = 15) |
| `EPCB_LayerId.DRILL_DRAWING` | 56 |
| `EPCB_LayerId.RATLINE` | 57 |
| `EPCB_LayerId.CUSTOM_1` | 71 |

Full list in [enums.md](enums.md#epcb_layerid).

- `TPCB_LayersOfRegion = TPCB_LayersOfCopper | EPCB_LayerId.MULTI`
- `TPCB_LayersOfCopper = TPCB_LayersOfInner | EPCB_LayerId.TOP | EPCB_LayerId.BOTTOM`
- `TPCB_LayersOfInner = EPCB_LayerId.INNER_1 | ... | EPCB_LayerId.INNER_30`

`EPCB_PrimitiveRegionRuleType` ("FOLLOW_REGION_RULE 即为约束区域" [FOLLOW_REGION_RULE is a constraint region]):

| Member | Value | Meaning |
|---|---|---|
| `NO_COMPONENTS` | 2 | 禁止元件 [no components] |
| `NO_WIRES` | 5 | 禁止布线 [no routing] |
| `NO_FILLS` | 6 | 禁止填充 [no fills] |
| `NO_POURS` | 7 | 禁止覆铜 [no copper pour] |
| `NO_INNER_ELECTRICAL_LAYERS` | 8 | 禁止内电层 [no inner plane] |
| `FOLLOW_REGION_RULE` | 9 | 约束区域 [constraint region] |

### Document-level repour, teardrops, net classes, differential pairs

| Feature | Exists? | API |
|---|---|---|
| Rebuild all copper | **Yes** | `eda.pcb_PrimitivePour.rebuildAllCopperRegions(): Promise<Array<IPCB_PrimitivePoured>>` (@beta, "ADD since EDA v4.1.103"; also rebuilds inner-plane copper; throws if the document is not active or not editable). Also `rebuildCopperRegions(primitiveIds?: Array<string>)` (pour-border-linked fills only, no inner planes, "ADD since EDA v5") and `rebuildCopperRegionsByLayer(layer: TPCB_LayersOfCopper \| Array<TPCB_LayersOfCopper>)` (v4.1.103). Per pour: `IPCB_PrimitivePour.rebuildCopperRegion()`. The remarks suggest running large rebuilds alone or inside `pcb_Document.beginCommandGroup`. |
| Teardrops | **No.** No occurrence of "teardrop" / "泪滴" anywhere in the .d.ts. | - |
| Net classes | Yes | `eda.pcb_Drc.createNetClass / deleteNetClass / modifyNetClassName / addNetToNetClass / removeNetFromNetClass / getAllNetClasses` |
| Differential pairs | Yes | `eda.pcb_Drc.createDifferentialPair / deleteDifferentialPair / modifyDifferentialPairName / modifyDifferentialPairPositiveNet / modifyDifferentialPairNegativeNet / getAllDifferentialPairs` |
| Equal-length groups, pad-pair groups | Yes | `eda.pcb_Drc.*EqualLengthNetGroup*`, `*PadPairGroup*` |
| Net rules, region rules | Yes | `eda.pcb_Drc.getNetRules / overwriteNetRules / getNetByNetRules / overwriteNetByNetRules / getRegionRules / overwriteRegionRules`, rule configurations `getRuleConfiguration ...` |

### Selection and region queries

```ts
// eda.pcb_SelectControl (@beta)
public getAllSelectedPrimitives_PrimitiveId(): Promise<Array<string>>;
public getAllSelectedPrimitives(): Promise<Array<IPCB_Primitive>>;
public getSelectedPrimitives(): Promise<Array<object>>;            // @deprecated: use getAllSelectedPrimitives
public doSelectPrimitives(primitiveIds: string | Array<string>): Promise<boolean>;
public clearSelected(): Promise<boolean>;
// also doCrossProbeSelect, getCurrentMousePosition

// eda.pcb_Document (@beta)
public getPrimitivesInRegion(left: number, right: number, top: number, bottom: number, leftToRight?: boolean): Promise<Array<IPCB_Primitive>>;
// leftToRight: "是否仅获取完全框选的图元，`false` 则触碰即获取" [true = only fully enclosed primitives; false = touching is enough]
public getPrimitiveAtPoint(x: number, y: number): Promise<IPCB_Primitive | undefined>;

// eda.pcb_Net
selectNet(net: string), unselectNet, getAllPrimitivesByNet, ...
```

Note: the `getPrimitivesInRegion` and the viewport APIs work only on the open, active document (line 531: "网表、DRC、图元遍历、区域查询等接口仅对已打开并激活的文档有效" [netlist, DRC, primitive iteration and region queries only work on an open, activated document]).

## Guide

Pages of the developer guide (prodocs.easyeda.com/en/api/guide/) saved on 2026-12-04 in [guide/](guide/index.md). The fetch tool returns processed text, so every page is marked as a summary except where noted; code blocks are as returned.

| Page | File | Fidelity |
|---|---|---|
| Guide index | [guide/index.md](guide/index.md) | summary |
| How to Get Started | [guide/how-to-start.md](guide/how-to-start.md) | summary; project tree and commands as returned |
| extension.json | [guide/extension-json.md](guide/extension-json.md) | field list summary; both JSON blocks as returned |
| Invoke APIs | [guide/invoke-apis.md](guide/invoke-apis.md) | summary |
| i18n | [guide/i18n.md](guide/i18n.md) | close to original, not guaranteed verbatim |
| Inline frame | [guide/inline-frame.md](guide/inline-frame.md) | summary |
| Error handling | [guide/error-handling.md](guide/error-handling.md) | prose summary; URL blocks as returned |
| Extensions marketplace | [guide/extensions-marketplace.md](guide/extensions-marketplace.md) | summary |
| Stability | [guide/stability.md](guide/stability.md) | summary |
| CLI | [guide/cli.md](guide/cli.md) | summary of first 100k of 165k characters |
| Ancillary projects, easyeda-api-sdk, pro-api-types | [guide/ancillary-projects.md](guide/ancillary-projects.md), [guide/easyeda-api-sdk.md](guide/easyeda-api-sdk.md), [guide/pro-api-types.md](guide/pro-api-types.md) | summary |
| Using extensions (user guide) | [guide/using-extension.md](guide/using-extension.md) | summary |

### Key facts we rely on

- **extension.json** ([guide/extension-json.md](guide/extension-json.md)): `name` 5-30 characters of lowercase letters, digits, `_`/`-`; `uuid` 32 characters, lowercase letters and digits only; `version` semver; `entry` is `./dist/index` in the SDK template ("No modification is recommended"); `headerMenus` keyed by page type (`home`, `blank`, `sch`, `symbol`, `pcb`, `footprint`, `pcbView`, `panel`, `panelView`), each menu with unique `id`, `title`, and `menuItems` (max two levels) or `registerFn`, not both on one level; `registerFn` is the name of a function exported (ES module) from the entry file (also in the .d.ts, line 9697: "扩展入口文件中导出的方法名" [name of a method exported from the extension entry file]); `activationEvents` is "in progress" with no documented values.
- **.eext packaging**: `npm run build` in the SDK writes the `.eext` to `./build/dist/`; `.edaignore` (gitignore syntax) excludes files. The format of the `.eext` itself is not documented on these pages.
- **Install/import**: V3 Advanced -> Extension Manager -> Import (or install from jlcext.com); V2 Settings -> Extensions -> Extension Manager... -> Import Extension. Per-extension enable state and permissions are set in the Installed list; "Show in top menu" off puts the menu under Advanced.
- **External Interaction permission**: the user guide only says it is needed for "external interactions, such as network access". The .d.ts is specific: "本接口需要使用者启用扩展的外部交互权限，如若未启用将始终 `throw Error`" [needs the user to enable the extension's external interaction permission, otherwise always throws]. It applies to: `sys_WebSocket.register/send/close`, `sys_ClientUrl.request`, all `sys_FileSystem` path/file methods (`getDocumentsPath`, `getEdaPath`, `getLibrariesPaths`, `getProjectsPaths`, `readFileFromFileSystem`, `saveFileToFileSystem`, `listFilesOfFileSystem`, `existsPathInFileSystem`, `createDirectoryInFileSystem`, `deleteFileInFileSystem`), `sys_HeaderMenu.insertSystemHeaderMenuItem/insertSystemHeaderMenus/removeSystemHeaderMenuItem`, all of `pcb_RightClickMenu`, `sch_RightClickMenu`, `sys_RightClickMenu`, and `sys_Window.hideStartPageQuickStartItems/hideStartPageSupportFloatBarItems`.
- **Contexts**: each extension has its own `eda` object, not shared with other extensions ([guide/invoke-apis.md](guide/invoke-apis.md)); extensions are "independent JavaScript scripts running under their own scope chains" ([guide/how-to-start.md](guide/how-to-start.md)). Standalone scripts (Advanced -> Run Script) get a fresh throwaway `eda` per run and cannot use extension-only APIs (the .d.ts marks several: "本接口仅扩展有效，在独立脚本环境内调用将始终 `throw Error`" [extension only; always throws in a standalone script]).
- **Lifecycle / activation**: **not stated** in the guide pages read or in the .d.ts. Nothing says when an `activate()` export runs, or whether a `registerFn` menu click runs in the same context as `activate()`. Treat that as unknown and test it.
- **Recovery**: `?safetyMode=true` on the editor URL disables extensions and scripts; `?DANGEROUS_OPERATION_DeleteExtensionStorage=true` deletes all extensions and scripts (unrecoverable). `cll=debug` + F12 x3 opens DevTools ([guide/error-handling.md](guide/error-handling.md), [guide/invoke-apis.md](guide/invoke-apis.md)).
- **CLI**: desktop client v4.1.70+ has `easyeda-pro` with a local bridge, `invoke` (JS in the editor, `--ext-uuid` picks the extension context) and an MCP mode ([guide/cli.md](guide/cli.md)).
