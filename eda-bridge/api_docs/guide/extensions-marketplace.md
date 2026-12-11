# Extensions Marketplace

Source: https://prodocs.easyeda.com/en/api/guide/extensions-marketplace.html
Fetched: 2026-12-04 with a fetch tool that returns processed text, not the raw page. **Whole page: (summary, not verbatim).** Code blocks are as the tool returned them.

- Marketplace: jlcext.com. Publish via **Extension Management** (upper right): upload, publish, versioning.
- Upload requirements: `extension.json` has `name`, `uuid`, `displayName`, `description`, `version`, `license`; at least one `categories` entry; own logo (1:1 recommended, PNG/JPEG, <= 5 MiB); valid `entry`; `name` not used by an extension with another `uuid`; detailed `README.md`; optional `CHANGELOG.md`; no private information.
- Upload the compiled `.eext`. The first upload creates a namespace; later uploads with the same `uuid` are grouped under it.
- Review is automatic; status becomes **Passed** when approved, otherwise see the notification for the reason.
- Namespaces can be downgraded and single versions unpublished from management.
