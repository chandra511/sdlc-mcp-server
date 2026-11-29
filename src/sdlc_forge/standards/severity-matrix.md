# Defect and incident severity

| Severity | Meaning | Examples | Response target | Blocks release |
|---|---|---|---|---|
| S1 Critical | System down, data loss or corruption, security breach; no workaround | login broken for everyone, payments double-charged, data exposed | start within 1 hour, fix or roll back same day | yes |
| S2 Major | A core feature is broken or badly degraded; workaround is painful | cannot export reports, 10× slower checkout | within 1 business day | yes |
| S3 Minor | A feature misbehaves with a reasonable workaround | wrong sort order, an edge-case validation error | planned into the next sprint | no |
| S4 Trivial | Cosmetic or wording issue | typo, misaligned icon | backlog | no |

**Priority** (P1–P4) is the business's order of fixing and can differ from severity.

Security findings use the scanner's severity (critical/high/medium/low). By default, critical and high
findings block promotion to staging and release until they are fixed or triaged with a written reason.
