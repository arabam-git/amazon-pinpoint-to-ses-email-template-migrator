#!/usr/bin/env python3
"""
migrate_pinpoint_to_sesv2.py

Migrates Amazon Pinpoint email templates to Amazon SES v2 format.
Supports:
  - Reading templates from local JSON files (--local-dir)
  - Reading templates from local HTML files (--local-dir)
  - Fetching templates from Pinpoint API (--from-pinpoint)
  - Dry-run mode to preview conversions without deploying
  - Deploying converted templates to SES v2
  - JSON report generation (--report)
  - Template size validation (500 KB SES limit)

Usage:
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --dry-run
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --deploy --region us-east-1
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --dry-run --report report.json
  python migrate_pinpoint_to_sesv2.py --from-pinpoint --region us-east-1 --deploy
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --keep-ses-tags --dry-run
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --add-unsubscribe-link --deploy
"""

import argparse
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SES_TEMPLATE_MAX_BYTES = 512_000  # 500 KB = 500 * 1024 bytes
EXIT_SUCCESS = 0
EXIT_PARTIAL_FAILURE = 1
EXIT_FATAL = 2


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

class HTMLTextExtractor(HTMLParser):
    """Extract plain text from HTML, stripping all tags."""

    def __init__(self):
        super().__init__()
        self._text = []
        self._skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self._skip = True
        elif tag in ('br', 'p', 'div', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self._text.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self._skip = False
        elif tag in ('p', 'div', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self._text.append('\n')

    def handle_data(self, data):
        if not self._skip:
            self._text.append(data)

    def get_text(self):
        text = ''.join(self._text)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()


def html_to_text(html):
    """Convert HTML to plain text."""
    if not html:
        return ''
    extractor = HTMLTextExtractor()
    extractor.feed(html)
    return extractor.get_text()


def extract_html_title(html):
    """Extract the <title> content from HTML, or return None."""
    if not html:
        return None
    match = re.search(r'<title[^>]*>(.*?)</title>', html, re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else None


# ---------------------------------------------------------------------------
# Placeholder conversion
# ---------------------------------------------------------------------------

def to_camel_case(name):
    """Convert PascalCase or any case to camelCase."""
    if not name:
        return name
    return name[0].lower() + name[1:]


def convert_placeholders(content):
    """
    Convert Pinpoint placeholder syntax to SES v2 Handlebars syntax.

    Pinpoint uses nested paths like:
      {{User.UserAttributes.FirstName}}
      {{Attributes.CompanyName}}
      {{User.UserId}}

    SES v2 uses simple Handlebars:
      {{firstName}}
      {{companyName}}
      {{userId}}
    """
    if not content:
        return content

    def replace_match(match):
        field = match.group(1)
        return "{{" + to_camel_case(field) + "}}"

    # Order matters: most specific patterns first
    content = re.sub(r'\{\{User\.UserAttributes\.(\w+)\}\}', replace_match, content)
    content = re.sub(r'\{\{Attributes\.(\w+)\}\}', replace_match, content)
    content = re.sub(r'\{\{User\.(\w+)\}\}', replace_match, content)

    return content


# ---------------------------------------------------------------------------
# ses:tags handling
# ---------------------------------------------------------------------------

def strip_ses_tags(html):
    """
    Remove ses:tags attributes from HTML <a> tags.

    Pinpoint and SES both support ses:tags for link click tracking.
    This function removes them when the customer is not using SES click tracking.
    """
    if not html:
        return html, []

    found_tags = re.findall(r'ses:tags="([^"]*)"', html)
    cleaned = re.sub(r'\s*ses:tags="[^"]*"', '', html)

    return cleaned, found_tags


# ---------------------------------------------------------------------------
# Unsubscribe link injection
# ---------------------------------------------------------------------------

def add_unsubscribe_link(html):
    """
    Add SES {{amazonSESUnsubscribeUrl}} link to HTML if not already present.

    NOTE: This placeholder only works when sending with ListManagementOptions.
    Without it, SES returns a Rendering Failure.
    """
    if not html:
        return html
    if '{{amazonSESUnsubscribeUrl}}' in html:
        return html

    unsubscribe_block = (
        '\n<div style="margin-top:30px;padding-top:20px;border-top:1px solid #ccc;'
        'text-align:center;font-size:12px;color:#999;">'
        '<p>Don\'t want these emails? '
        '<a href="{{amazonSESUnsubscribeUrl}}" style="color:#999;">Unsubscribe</a></p>'
        '</div>'
    )

    if '</body>' in html.lower():
        html = re.sub(
            r'(</body>)',
            unsubscribe_block + r'\1',
            html,
            flags=re.IGNORECASE,
        )
    else:
        html += unsubscribe_block

    return html


# ---------------------------------------------------------------------------
# Template size validation
# ---------------------------------------------------------------------------

def check_template_size(ses_template):
    """
    Check if the converted template exceeds the SES 500 KB limit.

    Returns (size_bytes, is_over_limit).
    SES limit: 500 KB per template including Subject, Html, and Text.
    Source: https://docs.aws.amazon.com/ses/latest/dg/quotas.html
    """
    tc = ses_template.get('TemplateContent', {})
    total = 0
    for field in ('Subject', 'Html', 'Text'):
        value = tc.get(field, '')
        if value:
            total += len(value.encode('utf-8'))
    return total, total > SES_TEMPLATE_MAX_BYTES


# ---------------------------------------------------------------------------
# Core conversion
# ---------------------------------------------------------------------------

def convert_template(pinpoint_template, keep_ses_tags=False, add_unsub=False):
    """
    Convert a single Pinpoint template dict to SES v2 format.

    Args:
        pinpoint_template: Dict with TemplateName and TemplateContent.
        keep_ses_tags: If True, preserve ses:tags attributes in HTML.
        add_unsub: If True, inject {{amazonSESUnsubscribeUrl}} link.

    Returns:
        Tuple of (ses_template_dict, conversion_report_dict).
    """
    template_name = pinpoint_template.get('TemplateName', 'UnknownTemplate')
    tc = pinpoint_template.get('TemplateContent', {})

    original_subject = tc.get('Subject', '')
    original_text = tc.get('TextPart', '')
    original_html = tc.get('HtmlPart', '')

    converted_subject = convert_placeholders(original_subject)
    converted_text = convert_placeholders(original_text)
    converted_html = convert_placeholders(original_html)

    # ses:tags handling
    removed_ses_tags = []
    if not keep_ses_tags:
        converted_html, removed_ses_tags = strip_ses_tags(converted_html)

    # Unsubscribe link injection (opt-in only)
    unsubscribe_added = False
    if add_unsub:
        before = converted_html
        converted_html = add_unsubscribe_link(converted_html)
        unsubscribe_added = (converted_html != before)

    ses_template = {
        'TemplateName': template_name,
        'TemplateContent': {
            'Subject': converted_subject,
            'Html': converted_html,
            'Text': converted_text,
        }
    }

    # Size check
    size_bytes, over_limit = check_template_size(ses_template)

    # Placeholder analysis
    pinpoint_vars = set()
    ses_vars = set()
    for field in [original_subject, original_text, original_html]:
        pinpoint_vars.update(re.findall(r'\{\{([\w.]+)\}\}', field or ''))
    for field in [converted_subject, converted_text, converted_html]:
        ses_vars.update(re.findall(r'\{\{(\w+)\}\}', field or ''))

    report = {
        'template_name': template_name,
        'source_type': 'HTML' if pinpoint_template.get('_source') == 'html' else 'JSON',
        'pinpoint_placeholders': sorted(pinpoint_vars),
        'ses_placeholders': sorted(ses_vars),
        'unsubscribe_added': unsubscribe_added,
        'ses_tags_removed': removed_ses_tags,
        'ses_tags_kept': keep_ses_tags,
        'size_bytes': size_bytes,
        'over_limit': over_limit,
        'structure_changes': {
            'TextPart -> Text': True,
            'HtmlPart -> Html': True,
        },
    }

    return ses_template, report


# ---------------------------------------------------------------------------
# Template sources
# ---------------------------------------------------------------------------

def load_local_templates(directory):
    """Load Pinpoint templates from local JSON and HTML files."""
    templates = []
    dir_path = Path(directory)
    if not dir_path.exists():
        print(f"Error: Directory '{directory}' does not exist.")
        sys.exit(EXIT_FATAL)

    # Load JSON templates
    for json_file in sorted(dir_path.glob('*.json')):
        try:
            with open(json_file) as f:
                data = json.load(f)
            if 'TemplateContent' in data and 'TemplateName' in data:
                templates.append((json_file.name, data))
                print(f"  Loaded (JSON): {json_file.name}")
            else:
                print(f"  Skipped (not a Pinpoint template): {json_file.name}")
        except json.JSONDecodeError as e:
            print(f"  Error reading {json_file.name}: {e}")

    # Load HTML templates
    for pattern in ('*.html', '*.htm'):
        for html_file in sorted(dir_path.glob(pattern)):
            try:
                html_content = html_file.read_text(encoding='utf-8')
                pinpoint_data = html_to_pinpoint_format(html_file.stem, html_content)
                templates.append((html_file.name, pinpoint_data))
                print(f"  Loaded (HTML): {html_file.name}")
            except Exception as e:
                print(f"  Error reading {html_file.name}: {e}")

    return templates


def html_to_pinpoint_format(filename, html_content):
    """
    Convert a raw HTML file into the Pinpoint template dict format
    so it can be processed by convert_template().
    """
    template_name = re.sub(r'[^a-zA-Z0-9_-]', '', filename.replace(' ', '-'))
    subject = extract_html_title(html_content) or template_name
    text_content = html_to_text(html_content)

    return {
        'TemplateName': template_name,
        'TemplateType': 'EMAIL',
        'TemplateDescription': f'Converted from HTML file: {filename}',
        'TemplateContent': {
            'Subject': subject,
            'HtmlPart': html_content,
            'TextPart': text_content,
        },
        '_source': 'html',
    }


def fetch_pinpoint_templates(region):
    """Fetch all email templates from Pinpoint API."""
    try:
        import boto3
    except ImportError:
        print("Error: boto3 is required. Install with: pip install boto3")
        sys.exit(EXIT_FATAL)

    pinpoint = boto3.client('pinpoint', region_name=region)
    templates = []

    try:
        response = pinpoint.list_templates(TemplateType='EMAIL')
        items = response.get('TemplatesResponse', {}).get('Item', [])

        for item in items:
            name = item['TemplateName']
            detail = pinpoint.get_email_template(TemplateName=name)
            template_data = detail.get('EmailTemplateResponse', {})
            templates.append((name, template_data))
            print(f"  Fetched: {name}")

    except Exception as e:
        print(f"Error fetching from Pinpoint: {e}")
        sys.exit(EXIT_FATAL)

    return templates


# ---------------------------------------------------------------------------
# Output and deployment
# ---------------------------------------------------------------------------

def save_converted_templates(converted, output_dir):
    """Save converted SES templates to output directory."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    saved = 0
    for ses_template, report in converted:
        if report['over_limit']:
            print(f"  ⚠ Skipped (over 500 KB): {report['template_name']} ({report['size_bytes']:,} bytes)")
            continue
        name = ses_template['TemplateName']
        file_path = out / f"{name}_ses.json"
        with open(file_path, 'w') as f:
            json.dump(ses_template, f, indent=2)
        print(f"  Saved: {file_path}")
        saved += 1

    return saved


def deploy_to_ses(converted, region, skip_existing=False):
    """
    Deploy converted templates to SES v2.

    Returns a dict with 'deployed', 'updated', 'skipped', 'failed' counts
    and a 'failures' list with details.
    """
    try:
        import boto3
    except ImportError:
        print("Error: boto3 is required. Install with: pip install boto3")
        sys.exit(EXIT_FATAL)

    ses = boto3.client('sesv2', region_name=region)
    results = {'deployed': 0, 'updated': 0, 'skipped': 0, 'failed': 0, 'failures': []}

    for ses_template, report in converted:
        name = ses_template['TemplateName']

        # Skip oversized templates
        if report['over_limit']:
            print(f"  ⚠ Skipped (over 500 KB): {name} ({report['size_bytes']:,} bytes)")
            results['skipped'] += 1
            continue

        try:
            ses.create_email_template(
                TemplateName=name,
                TemplateContent=ses_template['TemplateContent'],
            )
            print(f"  ✓ Deployed: {name}")
            results['deployed'] += 1

        except ses.exceptions.AlreadyExistsException:
            if skip_existing:
                print(f"  ⏭ Skipped (already exists): {name}")
                results['skipped'] += 1
            else:
                try:
                    ses.update_email_template(
                        TemplateName=name,
                        TemplateContent=ses_template['TemplateContent'],
                    )
                    print(f"  ✓ Updated: {name}")
                    results['updated'] += 1
                except Exception as e:
                    error_msg = str(e)
                    print(f"  ✗ Failed to update '{name}': {error_msg}")
                    results['failed'] += 1
                    results['failures'].append({'template': name, 'error': error_msg})

        except Exception as e:
            error_msg = str(e)
            print(f"  ✗ Failed to deploy '{name}': {error_msg}")
            results['failed'] += 1
            results['failures'].append({'template': name, 'error': error_msg})

    return results


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_dry_run_report(converted, keep_ses_tags, add_unsub):
    """Print a detailed dry-run report to stdout."""
    print("\n" + "=" * 70)
    print("DRY-RUN CONVERSION REPORT")
    print("=" * 70)
    print(f"Timestamp:  {datetime.now(timezone.utc).isoformat()}")
    print(f"Templates:  {len(converted)}")
    print(f"Options:    keep-ses-tags={keep_ses_tags}  add-unsubscribe-link={add_unsub}")

    over_limit_count = sum(1 for _, r in converted if r['over_limit'])
    if over_limit_count:
        print(f"\n⚠ WARNING: {over_limit_count} template(s) exceed the 500 KB SES limit and cannot be deployed.")

    print()

    for ses_template, report in converted:
        print("-" * 70)
        status = "⚠ OVER 500 KB LIMIT" if report['over_limit'] else "OK"
        print(f"Template: {report['template_name']}  (source: {report['source_type']})  [{status}]")
        print(f"Size: {report['size_bytes']:,} bytes / {SES_TEMPLATE_MAX_BYTES:,} bytes limit")
        print("-" * 70)

        print("\n  Placeholder Mapping:")
        pinpoint_set = report['pinpoint_placeholders']
        ses_set = report['ses_placeholders']
        ses_display = [v for v in ses_set if v != 'amazonSESUnsubscribeUrl']

        if pinpoint_set:
            for pv in pinpoint_set:
                parts = pv.split('.')
                field = parts[-1]
                mapped = to_camel_case(field)
                print(f"    {{{{  {pv}  }}}}  →  {{{{  {mapped}  }}}}")
        else:
            print("    (no Pinpoint-style placeholders found)")

        if report['ses_tags_kept']:
            print(f"\n  ses:tags: Kept (--keep-ses-tags enabled)")
        elif report['ses_tags_removed']:
            print(f"\n  ses:tags removed: {len(report['ses_tags_removed'])}")
            for tag in report['ses_tags_removed']:
                print(f"    ses:tags=\"{tag}\" — removed")
        else:
            print(f"\n  ses:tags: None found")

        print(f"\n  Unsubscribe link added: {'Yes' if report['unsubscribe_added'] else 'No'}")

        print("\n  Structure changes:")
        for change, applied in report['structure_changes'].items():
            print(f"    {change}: {'Applied' if applied else 'Skipped'}")

        print(f"\n  Converted Subject: {ses_template['TemplateContent']['Subject']}")

        html = ses_template['TemplateContent'].get('Html', '')
        if html:
            snippet = html[:200].replace('\n', ' ')
            print(f"  HTML preview: {snippet}...")

        print()

    print("=" * 70)
    print("DRY-RUN COMPLETE — No changes were made to AWS.")
    print("To deploy, re-run without --dry-run and add --deploy.")
    print("=" * 70)


def save_report_json(converted, report_path, keep_ses_tags, add_unsub):
    """Save the conversion report as a JSON file."""
    report_data = {
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'total_templates': len(converted),
        'options': {
            'keep_ses_tags': keep_ses_tags,
            'add_unsubscribe_link': add_unsub,
        },
        'summary': {
            'over_limit': sum(1 for _, r in converted if r['over_limit']),
            'ses_tags_removed_total': sum(len(r['ses_tags_removed']) for _, r in converted),
            'unsubscribe_links_added': sum(1 for _, r in converted if r['unsubscribe_added']),
        },
        'templates': [],
    }

    for ses_template, report in converted:
        report_data['templates'].append({
            'template_name': report['template_name'],
            'source_type': report['source_type'],
            'size_bytes': report['size_bytes'],
            'over_limit': report['over_limit'],
            'pinpoint_placeholders': report['pinpoint_placeholders'],
            'ses_placeholders': report['ses_placeholders'],
            'ses_tags_removed': report['ses_tags_removed'],
            'ses_tags_kept': report['ses_tags_kept'],
            'unsubscribe_added': report['unsubscribe_added'],
        })

    with open(report_path, 'w') as f:
        json.dump(report_data, f, indent=2)

    print(f"\n📄 Report saved to: {report_path}")


def print_deploy_summary(results):
    """Print a summary of deployment results."""
    print("\n" + "=" * 70)
    print("DEPLOYMENT SUMMARY")
    print("=" * 70)
    print(f"  Deployed (new):  {results['deployed']}")
    print(f"  Updated:         {results['updated']}")
    print(f"  Skipped:         {results['skipped']}")
    print(f"  Failed:          {results['failed']}")
    total = results['deployed'] + results['updated'] + results['skipped'] + results['failed']
    print(f"  Total:           {total}")

    if results['failures']:
        print("\n  Failed templates:")
        for f in results['failures']:
            print(f"    ✗ {f['template']}: {f['error']}")

    print("=" * 70)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description='Migrate Pinpoint email templates to Amazon SES v2',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Dry-run with local templates (default strips ses:tags, does NOT add unsubscribe link)
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --dry-run

  # Dry-run and save report as JSON
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --dry-run --report report.json

  # Keep ses:tags (for customers using SES click tracking)
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --keep-ses-tags --dry-run

  # Add SES unsubscribe link (requires sending with --list-management-options)
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --add-unsubscribe-link --dry-run

  # Convert and save to disk
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --output-dir ./ses-output

  # Convert and deploy to SES v2
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --region us-east-1 --deploy

  # Deploy but skip templates that already exist in SES
  python migrate_pinpoint_to_sesv2.py --local-dir ./templates --deploy --skip-existing

  # Fetch from Pinpoint API and deploy
  python migrate_pinpoint_to_sesv2.py --region us-east-1 --from-pinpoint --deploy
        """,
    )
    parser.add_argument('--region', default='us-east-1',
                        help='AWS region (default: us-east-1)')
    parser.add_argument('--local-dir', default=None,
                        help='Directory containing Pinpoint template JSON or HTML files')
    parser.add_argument('--from-pinpoint', action='store_true',
                        help='Fetch templates from Pinpoint API instead of local files')
    parser.add_argument('--output-dir', default=None,
                        help='Directory to save converted templates (default: ./output/ses-templates)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Preview conversions without saving or deploying')
    parser.add_argument('--deploy', action='store_true',
                        help='Deploy converted templates to SES v2')
    parser.add_argument('--keep-ses-tags', action='store_true',
                        help='Keep ses:tags attributes in HTML (default: strip them). '
                             'Use this if you have click tracking enabled on your SES configuration set.')
    parser.add_argument('--add-unsubscribe-link', action='store_true',
                        help='Inject {{amazonSESUnsubscribeUrl}} link into templates that do not have one. '
                             'Only use this if you send with --list-management-options.')
    parser.add_argument('--skip-existing', action='store_true',
                        help='Skip templates that already exist in SES instead of updating them')
    parser.add_argument('--report', default=None, metavar='FILE',
                        help='Save conversion report as JSON to the specified file')

    args = parser.parse_args()

    # Resolve default paths
    script_dir = Path(__file__).parent
    default_sample_dir = script_dir.parent / 'sample-templates'

    if args.output_dir:
        output_dir = args.output_dir
    else:
        output_dir = script_dir.parent / 'output' / 'ses-templates'

    # -------------------------------------------------------------------
    # Step 1: Load templates
    # -------------------------------------------------------------------
    print("\n📂 Loading Pinpoint templates...")

    if args.from_pinpoint:
        raw_templates = fetch_pinpoint_templates(args.region)
    else:
        local_dir = args.local_dir or str(default_sample_dir)
        raw_templates = load_local_templates(local_dir)

    if not raw_templates:
        print("\nNo templates found. Nothing to do.")
        sys.exit(EXIT_SUCCESS)

    print(f"\n  Found {len(raw_templates)} template(s).")

    # -------------------------------------------------------------------
    # Step 2: Convert
    # -------------------------------------------------------------------
    print("\n🔄 Converting templates to SES v2 format...")

    converted = []
    for source_name, pinpoint_data in raw_templates:
        ses_template, report = convert_template(
            pinpoint_data,
            keep_ses_tags=args.keep_ses_tags,
            add_unsub=args.add_unsubscribe_link,
        )
        converted.append((ses_template, report))
        status = "⚠ OVER LIMIT" if report['over_limit'] else "✓"
        print(f"  {status} Converted: {report['template_name']} ({report['size_bytes']:,} bytes)")

    # Size warnings
    over_limit = [r for _, r in converted if r['over_limit']]
    if over_limit:
        print(f"\n⚠ {len(over_limit)} template(s) exceed the 500 KB SES limit:")
        for r in over_limit:
            print(f"    {r['template_name']}: {r['size_bytes']:,} bytes")
        print("  These templates will be skipped during save/deploy.")
        print("  Optimize them (compress images, minify HTML) and re-run.")

    # -------------------------------------------------------------------
    # Step 3: Report
    # -------------------------------------------------------------------
    if args.report:
        save_report_json(converted, args.report, args.keep_ses_tags, args.add_unsubscribe_link)

    # -------------------------------------------------------------------
    # Step 4: Output
    # -------------------------------------------------------------------
    exit_code = EXIT_SUCCESS

    if args.dry_run:
        print_dry_run_report(converted, args.keep_ses_tags, args.add_unsubscribe_link)

    else:
        print(f"\n💾 Saving converted templates to: {output_dir}")
        saved = save_converted_templates(converted, output_dir)
        print(f"  {saved} template(s) saved.")

        if args.deploy:
            print(f"\n🚀 Deploying to SES v2 in {args.region}...")
            results = deploy_to_ses(converted, args.region, skip_existing=args.skip_existing)
            print_deploy_summary(results)

            if results['failed'] > 0:
                exit_code = EXIT_PARTIAL_FAILURE
        else:
            print(f"\n✅ Conversion complete!")
            print(f"   Converted templates saved to: {output_dir}")
            print("   To deploy to SES, re-run with --deploy")

    sys.exit(exit_code)


if __name__ == '__main__':
    main()
