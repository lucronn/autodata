"""Validate additive public lifecycle fixtures and reject unsafe combinations."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
import jsonschema
import yaml

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / 'packages/contracts/catalog/v1'

class CatalogLifecycleContract(unittest.TestCase):
    def test_public_fixtures_and_rejections(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema)
        fixtures = list((CATALOG / 'fixtures').glob('*.json'))
        self.assertEqual(len(fixtures), 9)
        for path in fixtures:
            with self.subTest(path=path.name):
                errors = list(validator.iter_errors(json.loads(path.read_text())))
                if path.name.startswith('rejected-'):
                    self.assertTrue(errors, path.name)
                else:
                    self.assertEqual(errors, [], str(errors))

    def test_universal_article_requires_a_completed_publication(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        validator = jsonschema.Draft202012Validator(schema)
        response = json.loads((CATALOG / 'fixtures/canonical-completed.json').read_text())
        document = response['article']['document']
        document['workshop_layout'] = ['reading', 'grid', '']
        document['universal_article'] = {
            'schema_version': '1.0', 'doc_type': 'procedure', 'title': 'Pump removal', 'summary': None,
            'applicability': {
                'years': None, 'makes_models': [], 'engines': [], 'transmissions': [],
                'drivetrains': [], 'vin_ranges': [], 'exclusions': None,
            },
            'identifiers': {'dtcs': [], 'bulletin_number': None, 'system_category': None, 'subsystems': []},
            'safety_and_alerts': [{'severity': 'warning', 'scope': 'removal', 'text': 'Disconnect the battery.'}],
            'prerequisites': [],
            'tools_and_materials': {
                'special_tools': [], 'standard_tools': [], 'consumables': [], 'one_time_use_parts': [],
            },
            'specifications': {
                'torque': [{'fastener': 'Pump bolts', 'value': '10 N·m', 'sequence_or_angle': None, 'notes': None}],
                'electrical_and_testing': [], 'mechanical_and_fluids': [],
            },
            'tsb_context': {'customer_concern': None, 'root_cause': None, 'affected_parts': []},
            'system_theory': [], 'diagnostic_workflows': [], 'pinouts_and_circuits': [],
            'service_procedures': [{'phase': 'removal', 'heading': None, 'steps': [{
                'step': 1, 'action': 'Take off the pump.', 'inline_specs': [], 'tool_refs': [],
                'caution': None, 'media_ref': None,
            }]}],
            'post_service_verification': [], 'media': [],
        }
        validator.validate(response)
        source = json.loads((CATALOG / 'fixtures/source-needs-review.json').read_text())
        source['article']['document']['universal_article'] = document['universal_article']
        self.assertFalse(validator.is_valid(source))

        for path, invalid in (
            (('schema_version',), '2.0'),
            (('doc_type',), 'internal'),
            (('identifiers', 'source_url'), 'https://supplier.invalid'),
            (('safety_and_alerts', 0, 'severity'), 'advice'),
            (('specifications', 'torque', 0, 'value'), 10),
            (('service_procedures', 0, 'steps', 0, 'step'), 0),
            (('service_procedures', 0, 'steps', 0, 'action'), ' '),
            (('media',), [{'ref_id': 'pump:1', 'media_type': None, 'caption': None, 'callouts': [], 'url': '/private'}]),
        ):
            with self.subTest(path=path):
                changed = deepcopy(response)
                target = changed['article']['document']['universal_article']
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = invalid
                self.assertFalse(validator.is_valid(changed))
        del document['universal_article']['identifiers']
        self.assertFalse(validator.is_valid(response))

    def test_universal_article_openapi_matches_lifecycle(self):
        api = ROOT / 'apps/api-go'
        lifecycle = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())['$defs']
        schemas = json.loads((api / 'openapi.json').read_text())['components']['schemas']
        yaml_schemas = yaml.safe_load((api / 'openapi.yaml').read_text())['components']['schemas']
        for key in ('CatalogDocument', 'CatalogUniversalArticle'):
            self.assertEqual(schemas[key], yaml_schemas[key])
        document = schemas['CatalogDocument']['properties']
        self.assertEqual(document['universal_article'], {'$ref': '#/components/schemas/CatalogUniversalArticle'})
        self.assertEqual(document['workshop_layout'], lifecycle['document']['properties']['workshop_layout'])

        # OpenAPI 3.0 expresses nullable strings differently from JSON Schema 2020-12.
        def json_schema(value):
            if not isinstance(value, dict):
                return value
            fields = {key: json_schema(child) for key, child in value.items()}
            if fields.pop('nullable', False):
                fields['type'] = [fields['type'], 'null']
            return fields

        self.assertEqual(json_schema(schemas['CatalogUniversalArticle']), lifecycle['universal_article'])

    def test_actual_r2_steps_preserve_optional_number_and_images(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        validator = jsonschema.Draft202012Validator(schema)
        article = json.loads((CATALOG / 'fixtures/canonical-completed.json').read_text())
        article['article']['steps'] = [{'action': 'Take off the pump.', 'instructions': [],
                                       'images': [], 'evidence_ids': ['e1', 'e2']}]
        self.assertEqual(list(validator.iter_errors(article)), [])
        for number in (0, -2):
            article['article']['steps'][0]['number'] = number
            self.assertEqual(list(validator.iter_errors(article)), [])
        article['article']['steps'][0]['number'] = 3
        article['article']['steps'][0]['images'] = [{'image_id': 'image-1', 'alt': 'Seal', 'status': 'available'}]
        self.assertEqual(list(validator.iter_errors(article)), [])
        article['article']['steps'][0]['images'][0]['storage_key'] = 'sources/private'
        self.assertTrue(list(validator.iter_errors(article)))

    def test_stored_source_can_advertise_an_automatic_correction(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        validator = jsonschema.Draft202012Validator(schema)
        article = json.loads((CATALOG / 'fixtures/source-needs-review.json').read_text())
        processing = article['article']['processing']
        processing.update(state='failed', error_code='CATALOG_REWRITE_UNAVAILABLE', check_for_correction=True)
        self.assertEqual(list(validator.iter_errors(article)), [])
        processing['check_for_correction'] = 'true'
        self.assertTrue(list(validator.iter_errors(article)))

        spec = json.loads((ROOT / 'apps/api-go/openapi.json').read_text())
        public_processing = spec['components']['schemas']['CatalogArticle']['properties']['processing']
        self.assertEqual(public_processing['properties']['check_for_correction']['type'], 'boolean')
        self.assertNotIn('check_for_correction', public_processing['required'])

    def test_source_reprojection_has_a_distinct_public_error_code(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        validator = jsonschema.Draft202012Validator(schema)
        article = json.loads((CATALOG / 'fixtures/source-needs-review.json').read_text())
        processing = article['article']['processing']
        processing['error_code'] = 'CATALOG_SOURCE_REPROJECTED'
        self.assertEqual(list(validator.iter_errors(article)), [])
        processing['error_code'] = 'SOURCE_ONLY_REPROJECTION'
        self.assertTrue(list(validator.iter_errors(article)))

        spec = json.loads((ROOT / 'apps/api-go/openapi.json').read_text())
        properties = spec['components']['schemas']['CatalogArticle']['properties']
        self.assertIn('CATALOG_SOURCE_REPROJECTED',
                      properties['processing']['properties']['error_code']['enum'])

    def test_authored_list_ordinals_and_nested_content(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        validator = jsonschema.Draft202012Validator(schema)
        article = json.loads((CATALOG / 'fixtures/canonical-completed.json').read_text())
        picture = {'image_id': 'figure-1', 'alt': 'Seal', 'status': 'available'}
        table = {'type': 'table', 'rows': [[{'text': 'Check alignment', 'blocks': [
            {'type': 'image', **picture},
        ]}]]}
        item = {'text': 'Check the seal.', 'number': 0, 'images': [picture], 'blocks': [table]}
        block = {'type': 'ordered_list', 'start': -2, 'items': ['Take off the pump.', item]}
        article['article']['document']['blocks'] = [block]
        self.assertEqual(list(validator.iter_errors(article)), [])
        for number in (True, '4', 2**31, -2**31 - 1):
            item['number'] = number
            with self.subTest(number=number):
                self.assertTrue(list(validator.iter_errors(article)))
        item['number'] = 0
        table['rows'][0][0]['blocks'][0]['storage_key'] = 'sources/private'
        self.assertTrue(list(validator.iter_errors(article)))

    def test_openapi_catalog_cascade_and_lifecycle(self):
        spec = json.loads((ROOT / 'apps/api-go/openapi.json').read_text())
        for path in ('/v1/catalog/years', '/v1/catalog/years/{year}/makes',
                     '/v1/catalog/years/{year}/makes/{make}/models',
                     '/v1/catalog/years/{year}/makes/{make}/models/{model}/configurations',
                     '/v1/catalog/vehicles/{vehicle_id}/articles',
                     '/v1/catalog/vehicles/{vehicle_id}/articles/{article_id}',
                     '/v1/catalog/vehicles/{vehicle_id}/articles/{article_id}/source',
                     '/v1/catalog/images/{token}'):
            self.assertIn(path, spec['paths'])
        detail = spec['paths']['/v1/catalog/vehicles/{vehicle_id}/articles/{article_id}']['get']
        for status in ('200','202','401','403','404','409','410','422','429','503'):
            self.assertIn(status, detail['responses'])
        article = spec['components']['schemas']['CatalogArticle']
        for field in ('canonical_article_id','source_revision_id','canonical_revision_id',
                      'content_origin','availability','view_revision','review_status','processing'):
            self.assertIn(field, article['properties'])

    def test_catalog_article_link_exposes_only_resolved_canonical_identity(self):
        schema = json.loads((CATALOG / 'article-lifecycle.schema.json').read_text())
        validator = jsonschema.Draft202012Validator(schema)
        article = json.loads((CATALOG / 'fixtures/canonical-completed.json').read_text())
        block = {'type': 'link', 'text': 'Read the related procedure'}
        article['article']['document']['blocks'] = [
            {'type': 'unordered_list', 'items': [{'text': '', 'blocks': [block]}]},
        ]
        self.assertEqual(list(validator.iter_errors(article)), [])
        block['target_article_id'] = '21391c07-417f-4c86-b9a7-d0b2670bb8a4'
        self.assertEqual(list(validator.iter_errors(article)), [])
        for invalid in (
            {'target_article_id': 'https://example.invalid/private'},
            {'target_ref_sha256': 'a' * 64},
            {'type': 'paragraph'},
        ):
            original = block.copy()
            with self.subTest(invalid=invalid):
                block.update(invalid)
                self.assertTrue(list(validator.iter_errors(article)))
            block.clear()
            block.update(original)

if __name__ == '__main__':
    unittest.main()
