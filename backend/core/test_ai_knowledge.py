import io
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from backend.apps.core.models import AIKnowledgeEntry
from backend.apps.packages.models import Package, SpecFileRevision
from backend.apps.projects.models import Project
from backend.core import ai_fixer

RPATH_ERROR = "ERROR   0001: file '/usr/bin/uwsgi' contains a standard rpath '/usr/lib64' in [/usr/lib64]"


class KnowledgeKeywordTests(TestCase):
    def test_signatures_without_package_names_are_keywords(self):
        self.assertIn('standard rpath', ai_fixer._extract_keywords(RPATH_ERROR))
        self.assertIn('globs did not match any module',
                      ai_fixer._extract_keywords('ValueError: Globs did not match any module: foo'))
        self.assertIn('union requirement is invalid', ai_fixer._extract_keywords(
            "Requirement 'django (>=4.0,<5.0 || >=5.0,<6.0)' from hook generated metadata is invalid"))

    def test_namespace_conflict_signatures_ignore_site_packages_prefix(self):
        keywords = ai_fixer._extract_keywords(
            'file /usr/lib/python3.12/site-packages/delinea/secrets/__init__.py '
            'conflicts with file from package python3-python-tss-sdk-1.0.el10'
        )
        self.assertIn('delinea/secrets/__init__.py', keywords)
        self.assertIn('conflicts with file from package', keywords)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class KnowledgeExportImportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('admin', email='admin@example.invalid', password='x', is_staff=True)
        project = Project.objects.create(name='p', owner=self.user, git_url='https://example.invalid/p.git')
        package = Package.objects.create(project=project, name='uwsgi', version='2.0.30')
        SpecFileRevision.objects.create(
            package=package, content='spec', commit_message='Auto-fixed: rpath',
            ai_taught=True, ai_taught_note='Add QA_RPATHS export after %install',
            fix_context={'error_excerpt': RPATH_ERROR,
                         'error_keywords': sorted(ai_fixer._extract_keywords(RPATH_ERROR)),
                         'actions': ['manual_taught_fix']},
        )
        SpecFileRevision.objects.create(
            package=package, content='spec', commit_message='AI-fixed: unverified',
            fix_context={'error_excerpt': 'x', 'error_keywords': ['x-y'], 'actions': []},
        )

    def test_export_contains_taught_but_not_unverified_fixes(self):
        document = ai_fixer.export_knowledge()
        self.assertEqual(document['format'], ai_fixer.KNOWLEDGE_FORMAT)
        self.assertEqual([e['description'] for e in document['entries']], ['Add QA_RPATHS export after %install'])
        self.assertEqual(len(ai_fixer.export_knowledge(include_unverified=True)['entries']), 2)

    def test_import_is_idempotent_and_used_for_retrieval(self):
        document = ai_fixer.export_knowledge()
        SpecFileRevision.objects.all().delete()

        self.assertEqual(ai_fixer.import_knowledge(document)['created'], 1)
        self.assertEqual(ai_fixer.import_knowledge(document), {'created': 0, 'updated': 1, 'skipped': 0})

        examples = ai_fixer.get_past_fix_examples("file '/usr/bin/x' contains a standard rpath '/usr/lib64'")
        self.assertEqual(examples[0]['descriptions'], 'Add QA_RPATHS export after %install')
        self.assertTrue(examples[0]['taught'])
        # Re-export keeps imported entries so knowledge can be redistributed.
        self.assertEqual(len(ai_fixer.export_knowledge()['entries']), 1)

    def test_import_recomputes_missing_keywords_and_rejects_bad_documents(self):
        result = ai_fixer.import_knowledge({
            'format': ai_fixer.KNOWLEDGE_FORMAT, 'version': 1,
            'entries': [{'error_excerpt': RPATH_ERROR, 'description': 'hand written'}, {'description': ''}, 'junk'],
        })
        self.assertEqual(result, {'created': 1, 'updated': 0, 'skipped': 2})
        self.assertIn('standard rpath', AIKnowledgeEntry.objects.get().error_keywords)
        with self.assertRaises(ValueError):
            ai_fixer.import_knowledge({'format': 'other', 'entries': []})
        with self.assertRaises(ValueError):
            ai_fixer.import_knowledge({'format': ai_fixer.KNOWLEDGE_FORMAT, 'version': 99, 'entries': []})

    def test_namespace_conflict_lesson_matches_installed_path(self):
        excerpt = ('file delinea/secrets/__init__.py conflicts with file from package '
                   'python3-python-tss-sdk')
        ai_fixer.import_knowledge({
            'format': ai_fixer.KNOWLEDGE_FORMAT, 'version': 1,
            'entries': [{'error_excerpt': excerpt, 'description': 'Keep one owner for shared files',
                         'taught': True, 'feedback': 'correct'}],
        })
        examples = ai_fixer.get_past_fix_examples(
            'file /usr/lib/python3.12/site-packages/delinea/secrets/__init__.py '
            'conflicts with file from package python3-python-tss-sdk-1.0.el10'
        )
        self.assertEqual(examples[0]['descriptions'], 'Keep one owner for shared files')

    def test_management_command_round_trip(self):
        out = io.StringIO()
        call_command('ai_knowledge', 'export', stdout=out)
        document = json.loads(out.getvalue())
        with mock.patch('sys.stdin', io.StringIO(json.dumps(document))):
            out = io.StringIO()
            call_command('ai_knowledge', 'import', '-', stdout=out)
        self.assertIn('1 created', out.getvalue())

    def test_api_export_and_admin_only_import(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get('/api/settings/ai_knowledge_export/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment;', response['Content-Disposition'])
        document = json.loads(response.content)

        upload = io.BytesIO(json.dumps(document).encode())
        upload.name = 'knowledge.json'
        response = client.post('/api/settings/ai_knowledge_import/', {'file': upload}, format='multipart')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['created'], 1)

        regular = get_user_model().objects.create_user('user', email='user@example.invalid', password='x')
        client.force_authenticate(regular)
        response = client.post('/api/settings/ai_knowledge_import/', document, format='json')
        self.assertEqual(response.status_code, 403)
