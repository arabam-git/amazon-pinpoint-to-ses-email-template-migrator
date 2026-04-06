# Amazon Pinpoint to Amazon SES v2 Email Template Migrator

This script automates the migration of Amazon Pinpoint email templates to Amazon SES v2 format. It converts placeholder syntax, renames template fields, handles click tracking attributes, validates against SES limits, and can deploy directly to SES v2.

Amazon Pinpoint is reaching end of support on October 30, 2026. Customers who use Pinpoint for email sending need to migrate their email templates to Amazon SES v2. See [Migrating from Amazon Pinpoint](https://docs.aws.amazon.com/pinpoint/latest/userguide/migrate.html) for the official migration overview.

## Features

- Converts Pinpoint nested placeholders (`{{User.UserAttributes.FirstName}}`) to SES Handlebars (`{{firstName}}`)
- Renames `HtmlPart` → `Html`, `TextPart` → `Text`
- Reads HTML files directly — extracts `<title>` as Subject, auto-generates plain text
- Strips `ses:tags` attributes by default (preserves with `--keep-ses-tags`)
- Optionally injects `{{amazonSESUnsubscribeUrl}}` link (`--add-unsubscribe-link`)
- Validates templates against the 500 KB SES limit
- Deploys directly to SES v2 with create/update logic
- Generates a JSON audit report (`--report`)
- Fetches templates directly from the Pinpoint API (`--from-pinpoint`)

## Prerequisites

- Python 3.8+
- boto3 (required only for `--deploy` and `--from-pinpoint`): `pip3 install boto3`
- AWS CLI v2 configured with credentials
- IAM permissions:
  - For deployment: `sesv2:CreateEmailTemplate`, `sesv2:UpdateEmailTemplate`
  - For Pinpoint API fetch: `pinpoint:ListTemplates`, `pinpoint:GetEmailTemplate`
  - For sending test emails: `sesv2:SendEmail`

## Quick start

### Convert a single template

```bash
# Preview the conversion (no changes made)
python3 migrate_pinpoint_to_sesv2.py --local-dir ./my-templates --dry-run

# Deploy to SES
python3 migrate_pinpoint_to_sesv2.py --local-dir ./my-templates --region us-east-1 --deploy

# Verify
aws sesv2 get-email-template --template-name WelcomeEmailTemplate --region us-east-1
```

### Convert multiple templates with a report

```bash
# Dry-run with JSON report
python3 migrate_pinpoint_to_sesv2.py \
  --local-dir ./all-templates \
  --dry-run \
  --report migration-report.json

# Deploy all
python3 migrate_pinpoint_to_sesv2.py \
  --local-dir ./all-templates \
  --region us-east-1 \
  --deploy
```

### Fetch directly from Pinpoint API

```bash
python3 migrate_pinpoint_to_sesv2.py --from-pinpoint --region us-east-1 --dry-run
python3 migrate_pinpoint_to_sesv2.py --from-pinpoint --region us-east-1 --deploy
```

## Command-line options

| Flag | Description | Default |
|---|---|---|
| `--region` | AWS region | `us-east-1` |
| `--local-dir` | Directory containing template files (JSON, HTML, HTM) | `../sample-templates` |
| `--from-pinpoint` | Fetch templates from Pinpoint API instead of local files | Off |
| `--output-dir` | Directory to save converted SES JSON files | `../output/ses-templates` |
| `--dry-run` | Preview conversions — no files written, no API calls | Off |
| `--deploy` | Deploy converted templates to SES v2 | Off |
| `--keep-ses-tags` | Keep `ses:tags` attributes in HTML (for click tracking) | Off (strip) |
| `--add-unsubscribe-link` | Inject `{{amazonSESUnsubscribeUrl}}` link | Off |
| `--skip-existing` | Skip templates that already exist in SES instead of updating | Off (update) |
| `--report FILE` | Save conversion report as JSON | Off |

## Exit codes

| Code | Meaning |
|---|---|
| `0` | All operations completed successfully |
| `1` | Partial failure — some templates failed to deploy |
| `2` | Fatal error — missing directory, missing boto3, etc. |

## What changes between Pinpoint and SES templates

| Aspect | Amazon Pinpoint | Amazon SES v2 |
|---|---|---|
| Template fields | `HtmlPart`, `TextPart` | `Html`, `Text` |
| Placeholder syntax | `{{User.UserAttributes.FirstName}}` | `{{firstName}}` |
| Simple placeholders | `{{FirstName}}` | `{{FirstName}}` (no change) |
| Link click tracking | `ses:tags` attribute on `<a>` tags | Click tracking via configuration set |
| Template size limit | N/A | 500 KB per template |

## Supported input formats

| Format | Extension | Processing |
|---|---|---|
| Pinpoint JSON | `.json` | Must contain `TemplateName` and `TemplateContent` with `Subject`, `HtmlPart`, `TextPart` |
| HTML email | `.html`, `.htm` | Subject extracted from `<title>` tag, plain text auto-generated |

## Sample templates

The `sample-templates/` directory contains example Pinpoint templates you can use to test the script:

```bash
python3 migrate_pinpoint_to_sesv2.py --local-dir ./sample-templates --dry-run
```

## Limitations

- Migrates email templates only — not segments, campaigns, or journeys
- Templates over 500 KB are flagged and skipped
- Placeholder conversion handles Pinpoint standard nested paths (`User.UserAttributes.*`, `Attributes.*`, `User.*`). Custom helper functions or conditional logic are not converted.
- The `--add-unsubscribe-link` flag injects a generic unsubscribe block

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
