"""
Export or import what the AI fixer has learned.

    python manage.py ai_knowledge export -o knowledge.json [--include-unverified]
    python manage.py ai_knowledge import knowledge.json
"""
import json
import sys

from django.core.management.base import BaseCommand, CommandError

from backend.core import ai_fixer


class Command(BaseCommand):
    help = 'Export or import AI fixer learned knowledge as portable JSON'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)
        export = sub.add_parser('export', help='Write learned knowledge to a file (or stdout)')
        export.add_argument('-o', '--output', default='-', help='Output file, "-" for stdout')
        export.add_argument('--include-unverified', action='store_true',
                            help='Also export AI fixes without user feedback')
        load = sub.add_parser('import', help='Load learned knowledge from a file')
        load.add_argument('path', help='Knowledge JSON file, "-" for stdin')

    def handle(self, *args, **options):
        if options['action'] == 'export':
            document = ai_fixer.export_knowledge(include_unverified=options['include_unverified'])
            text = json.dumps(document, indent=2, sort_keys=True) + '\n'
            if options['output'] == '-':
                self.stdout.write(text, ending='')
            else:
                with open(options['output'], 'w', encoding='utf-8') as fh:
                    fh.write(text)
                self.stderr.write(f'Exported {len(document["entries"])} entries to {options["output"]}')
            return

        path = options['path']
        try:
            if path == '-':
                document = json.load(sys.stdin)
            else:
                with open(path, encoding='utf-8') as fh:
                    document = json.load(fh)
            result = ai_fixer.import_knowledge(document, source=path)
        except (OSError, json.JSONDecodeError, ValueError) as e:
            raise CommandError(str(e)) from e
        self.stdout.write(
            f'Imported knowledge: {result["created"]} created, '
            f'{result["updated"]} updated, {result["skipped"]} skipped'
        )
