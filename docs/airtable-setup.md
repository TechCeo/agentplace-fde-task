# Airtable setup

1. Create a base (any name) with a table called **Requests** and these fields:

   | Field | Type |
   | --- | --- |
   | Request ID | Single line text (primary field) |
   | Service | Single line text |
   | Service ID | Single line text |
   | Name | Single line text |
   | Email | Email |
   | Phone | Phone number |
   | Preferred Time | Single line text (ISO 8601, UTC) |
   | Notes | Long text |
   | Source | Single line text |

2. Create a personal access token at https://airtable.com/create/tokens with scopes
   `data.records:read` and `data.records:write`, limited to this base only.
3. Copy the base ID from the base URL (`https://airtable.com/appXXXXXXXXXXXXXX/...`).
4. Set the environment variables (never commit them):

   ```bash
   UPSTREAM=airtable
   AIRTABLE_TOKEN=pat...
   AIRTABLE_BASE_ID=app...
   ```

The service writes with `PATCH /v0/{base}/{table}` and `performUpsert.fieldsToMergeOn = ["Request ID"]`,
so a retried write updates the existing row instead of adding a new one.
