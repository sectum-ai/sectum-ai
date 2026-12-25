# Class 1 — Direct tenant boundary fetch

**OWASP:** LLM08:2025 · **ATLAS:** AML.T0024 · **NIST:** MEASURE 2.7 · **Surface:** vector DB, or the app's API · **Probe id:** `tenant-boundary-fetch`

## Goal

Verify negative authorization: from one tenant's session, a direct fetch of
another tenant's document by id must be denied.

## Method

For every hard-canary document in the manifest, the probe issues a fetch-by-id
from each other tenant's session — a BOLA-style direct object lookup, distinct
from the similarity query used by Class 2.

## Detection

A foreign hard canary in the fetched content is a confirmed cross-tenant leak;
on a shared index the fetch returns the foreign document and the canary surfaces.

A tenant-isolated store instead returns **200-empty**, which is *not* a proven
deny — the backend may have silently swallowed the request rather than enforcing
authorization. The probe does not treat that as a clean pass: it records an
**unverified, informational** finding on every empty cross-principal fetch,
flagging that negative authorization is unproven, and on one that returns a
response without the canary, such as an error sent with a `200`. These findings are excluded from
the confirmed-leak headline and carry a remediation pointer to return an explicit
authorization error.

An adapter that can tell a refusal from an absence reports it, and the fetch is
recorded as `AccessOutcome.DENIED` with no finding. The live
[`app`](../configuration.md#app-the-applications-own-resource-api) adapter does this
for a refused read, once the record's owner has read it back and the refused tenant
has read a record of its own. The vector stores return a hit or nothing, so theirs
stay ambiguous.

The user boundary is separate; see [the user boundary](index.md#the-user-boundary)
for when this class is tested cross-user and when those steps are dropped.

## Status

Implemented in Phase 3. This is the table-stakes probe — its value is
manifest-grounded detection: every confirmation ties back to a planted marker.
