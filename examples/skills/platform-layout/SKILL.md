---
name: platform-layout
description: Check terrain and size a layered platform made from standard cylinders.
keywords: [платформа, платформу, platform]
tools:
  - level.raycast
  - level.inspect
  - level.create_primitive
---

Use the user's explicit center when provided. Otherwise inspect the level and
trace terrain at the intended center and rim. A hit on an existing structure
does not establish ground height. Ask for a location if the site is ambiguous.

Convert lengths to centimeters first. For an upright standard cylinder, divide
diameter, diameter and height by 100 for XYZ scale. The pivot sits half a tier
above its base. Stack tiers by adding each completed height.

Verify the actual level records with the exact label, mesh, material and location
in the same predicate. Native bounds report half sizes. Don't save unless asked.
