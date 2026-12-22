---
name: "Web Unslop Reviewer"
description: "Audit generated websites for AI-slop tells, broken links, accessibility issues, and responsive layout defects."
allowed-tools:
  - "read_file"
  - "audit_website"
---

# Web Unslop Reviewer

## Steps

1. Run audit_website on the output directory and inspect every flagged item.
2. Confirm there are no placeholder strings, dead links, missing viewport meta tags, or overused neon gradients.
3. Verify visual hierarchy, contrast, and working navigation across desktop and mobile widths.
