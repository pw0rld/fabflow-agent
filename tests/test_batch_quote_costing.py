"""Independent values for batch quoting; synthetic geometry is not CAD accuracy."""
import copy
import csv
import io
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from batch_quote_costing import calculate_batch, render_artifact, validate_settings

SHA = 'a' * 64


def settings(**changes):
    result = {'order_sets': 3, 'pricing_method': 'cost_plus', 'rate_percent': '20',
              'material_profile': 'carbon_steel', 'rate_profile': 'demo-v1',
              'demo_confirmed': True, 'scope_confirmed': True}
    result.update(changes)
    return result


def solid(index, definition='plate', path=None, volume=1000000, name='Plate', grade=None, valid=True, closed=True):
    return {'id': 'S' + str(index), 'definition_id': definition,
            'occurrence_path': path if path is not None else ['assembly', str(index)],
            'name': name, 'volume_mm3': volume, 'topology': {'valid': valid, 'closed': closed},
            'material': {'status': 'candidate' if grade else 'not_found', 'value': grade},
            'mesh': {'positions': [0, 0, 0], 'indices': []}, 'thumbnail': '/private/never-export.png'}


def document(solids, *, file_id='F001', name='assembly.stp', status='ready'):
    return {'id': file_id, 'name': name, 'relative_path': 'drawings/' + name, 'sha256': SHA,
            'status': status, 'error': None, 'geometry': {'output_unit': 'mm', 'source_sha256': SHA,
            'solids': solids, 'private_path': '/private/never-export/geometry.json'}}


class BatchQuoteCostingTests(unittest.TestCase):
    def known_case(self):
        # Two identical plates and four bought screws in each of three sets.
        # 1e6 mm³ steel plate = 7.85 kg; each screw = .00785 kg.
        made = [solid(1, 'plate/solid-1'), solid(2, 'plate/solid-1')]
        bought = [solid(i, 'screw/solid-1', name='M4x20', volume=1000) for i in range(3, 7)]
        return document(made + bought)

    def test_explicit_choices_are_required_and_gross_margin_is_bounded(self):
        for changes in ({'order_sets': True}, {'order_sets': 0}, {'rate_percent': None},
                        {'rate_percent': 'NaN'}, {'rate_percent': 20}, {'demo_confirmed': False},
                        {'scope_confirmed': False}, {'material_profile': 'unknown'},
                        {'rate_profile': 'factory-real'}, {'pricing_method': 'gross_margin', 'rate_percent': '100'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_settings(settings(**changes))
        incomplete = settings()
        incomplete.pop('rate_percent')
        with self.assertRaises(ValueError):
            validate_settings(incomplete)
        self.assertEqual(validate_settings(settings(rate_percent='0'))['rate_percent'], '0')

    def test_known_cost_plus_values_and_kg_units(self):
        result = calculate_batch([self.known_case()], settings())
        self.assertEqual(len(result['lines']), 2)
        made, bought = result['lines']
        self.assertEqual((made['quantity_per_set'], made['quantity_total']), (2, 6))
        self.assertEqual(made['estimated_net_weight_kg'], '7.85')
        self.assertEqual(made['estimated_set_net_weight_kg'], '15.7')
        self.assertEqual(made['estimated_total_net_weight_kg'], '47.1')
        self.assertEqual(made['material_usage_kg'], '9.23529412')
        self.assertEqual(made['material_cost'], '332.47')
        self.assertEqual(made['process_cost'], '376.80')
        self.assertEqual(made['setup_cost'], '30.00')
        self.assertEqual(made['total_cost'], '739.27')
        self.assertEqual(made['unit_cost'], '123.21')
        self.assertEqual(made['unit_price'], '147.85')
        self.assertEqual(made['total_price'], '887.10')
        self.assertEqual((bought['quantity_per_set'], bought['quantity_total']), (4, 12))
        self.assertEqual(bought['mode'], 'buy')
        self.assertEqual(bought['purchase_cost'], '9.60')
        self.assertEqual(bought['unit_price'], '0.96')
        self.assertEqual(bought['total_price'], '11.52')
        self.assertIsNone(bought['material_usage_kg'])
        self.assertEqual(result['totals']['total_cost'], '748.87')
        self.assertEqual(result['totals']['total_price'], '898.62')
        self.assertEqual(result['weight_summary']['estimated_set_net_weight_kg'], '15.7314')
        self.assertEqual(result['weight_summary']['estimated_total_net_weight_kg'], '47.1942')
        self.assertEqual(result['totals']['unpriced_lines'], 0)

    def test_target_margin_uses_a_different_formula(self):
        result = calculate_batch([self.known_case()], settings(pricing_method='gross_margin'))
        self.assertEqual(result['lines'][0]['unit_price'], '154.01')
        self.assertEqual(result['lines'][0]['total_price'], '924.06')
        self.assertEqual(result['lines'][1]['unit_price'], '1.00')
        self.assertEqual(result['totals']['total_price'], '936.06')

    def test_composite_solids_count_occurrences_instead_of_meshes(self):
        bodies = [solid(1, 'part/solid-1', ['root', 'a'], volume=400000),
                  solid(2, 'part/solid-2', ['root', 'a'], volume=600000),
                  solid(3, 'part/solid-1', ['root', 'b'], volume=400000),
                  solid(4, 'part/solid-2', ['root', 'b'], volume=600000)]
        result = calculate_batch([document(bodies)], settings())
        self.assertEqual(len(result['lines']), 1)
        line = result['lines'][0]
        self.assertEqual(line['quantity_per_set'], 2)
        self.assertEqual(line['native_solid_count'], 4)
        self.assertEqual(line['volume_mm3'], '1000000')
        self.assertEqual(line['estimated_net_weight_kg'], '7.85')
        self.assertEqual(line['setup_cost'], '30.00')

    def test_source_files_never_merge_same_native_definitions(self):
        first = document([solid(1, 'part/solid-1')])
        second = document([solid(2, 'part/solid-1')], file_id='F002', name='other.stp')
        result = calculate_batch([first, second], settings())
        self.assertEqual(len(result['lines']), 2)
        self.assertEqual([line['quantity_per_set'] for line in result['lines']], [1, 1])
        self.assertEqual(result['totals']['setup_cost'], '60.00')

    def test_missing_or_ambiguous_identity_does_not_invent_quantity(self):
        examples = [
            [solid(1, definition=None)],
            [solid(1, 'part/solid-1', path=[])],
            [solid(1, 'part/solid-1', ['root', 'a']), solid(2, 'part/solid-1', ['root', 'a'])],
            [solid(1, 'part/solid-1', ['root', 'a']), solid(2, 'part/solid-2', ['root', 'b'])],
            [solid(1, 'part/solid-1', volume=1000000), solid(2, 'part/solid-1', volume=1100000)],
        ]
        for bodies in examples:
            with self.subTest(bodies=bodies):
                result = calculate_batch([document(bodies)], settings())
                self.assertTrue(all(line['quantity_per_set'] is None for line in result['lines']))
                self.assertTrue(all(not line['priced'] for line in result['lines']))
                self.assertIsNone(result['totals']['total_price'])
                self.assertIsNone(result['weight_summary']['estimated_total_net_weight_kg'])
                self.assertGreater(result['weight_summary']['missing_estimated_lines'], 0)

    def test_known_grade_overrides_selected_fallback_but_generic_steel_does_not(self):
        known = calculate_batch([document([solid(1, grade='SUS316')])], settings(material_profile='al5052'))['lines'][0]
        self.assertEqual(known['material_raw'], 'SUS316')
        self.assertEqual(known['material_profile'], 'ss316')
        self.assertEqual(known['density_kg_m3'], '7980')
        self.assertEqual(known['estimated_net_weight_kg'], '7.98')
        self.assertEqual(known['material_rate'], '28')
        self.assertEqual(known['confidence'], 'cad_material')
        generic = calculate_batch([document([solid(1, grade='Steel')])], settings(material_profile='al5052'))['lines'][0]
        self.assertEqual(generic['material_raw'], 'Steel')
        self.assertEqual(generic['material_profile'], 'al5052')
        self.assertEqual(generic['estimated_net_weight_kg'], '2.68')
        self.assertEqual(generic['confidence'], 'assumed_material')
        self.assertIn('未完整确认', generic['material_assumption'])

    def test_invalid_geometry_can_estimate_but_cannot_price(self):
        good = document([solid(1)])
        bad = document([solid(2, valid=False, volume=500000)], file_id='F002', name='bad.stp')
        result = calculate_batch([good, bad], settings())
        line = result['lines'][1]
        self.assertEqual(line['confidence'], 'low')
        self.assertEqual(line['estimated_net_weight_kg'], '3.925')
        self.assertEqual(line['estimated_total_net_weight_kg'], '11.775')
        self.assertFalse(line['priced'])
        self.assertIsNone(line['total_cost'])
        self.assertIsNone(line['total_price'])
        self.assertIsNone(line['material_usage_kg'])
        self.assertEqual(result['totals']['priced_lines'], 1)
        self.assertEqual(result['totals']['unpriced_lines'], 1)
        self.assertEqual(result['pricing_scope'], '已计价范围')
        self.assertEqual(result['weight_summary']['estimated_total_net_weight_kg'], '35.325')
        self.assertEqual(result['weight_summary']['low_confidence_total_net_weight_kg'], '11.775')

    def test_nonpositive_volume_or_failed_file_keeps_totals_unknown(self):
        for bad_volume in (0, -1, None, 'NaN'):
            with self.subTest(bad_volume=bad_volume):
                result = calculate_batch([document([solid(1, volume=bad_volume)])], settings())
                self.assertIsNone(result['totals']['total_price'])
                self.assertIsNone(result['weight_summary']['estimated_total_net_weight_kg'])
        failed = document([], status='failed')
        failed['error'] = '读取失败'
        result = calculate_batch([self.known_case(), failed], settings())
        self.assertEqual(result['totals']['total_price'], '898.62')
        self.assertEqual(result['totals']['unpriced_lines'], 1)
        self.assertIsNone(result['weight_summary']['estimated_total_net_weight_kg'])
        self.assertEqual(result['weight_summary']['known_total_net_weight_kg'], '47.1942')
        placeholder = result['lines'][-1]
        self.assertEqual(placeholder['quantity_per_set'], 1)  # original root scope only
        self.assertEqual(placeholder['quantity_total'], 3)
        self.assertIn('根装配占位', placeholder['notes'][0])

    def test_attachments_add_no_invented_parts_or_process_charges(self):
        attachment = {'id': 'F002', 'name': 'requirements.png', 'relative_path': 'requirements.png',
                      'sha256': 'b' * 64, 'status': 'reference', 'error': None}
        baseline = calculate_batch([self.known_case()], settings())
        result = calculate_batch([self.known_case(), attachment], settings())
        self.assertEqual(result['lines'], baseline['lines'])
        self.assertEqual(result['totals'], baseline['totals'])
        self.assertEqual(len(result['source_files']), 2)
        self.assertTrue(any('未自动解释' in note for note in result['limitations']))
        only = calculate_batch([attachment], settings())
        self.assertEqual(only['lines'], [])
        self.assertIsNone(only['totals']['total_price'])

    def test_geometry_identity_or_units_mismatch_excludes_the_file(self):
        for field, value in (('source_sha256', 'b' * 64), ('output_unit', 'inch')):
            doc = self.known_case()
            doc['geometry'][field] = value
            result = calculate_batch([doc], settings())
            self.assertEqual(result['source_files'][0]['status'], 'failed')
            self.assertIsNone(result['totals']['total_price'])
            self.assertIsNone(result['lines'][0]['estimated_net_weight_kg'])

    def test_public_result_is_deterministic_and_does_not_export_geometry(self):
        docs, choices = [self.known_case()], settings()
        originals = copy.deepcopy((docs, choices))
        first = calculate_batch(docs, choices)
        self.assertEqual((docs, choices), originals)
        self.assertEqual(first, calculate_batch(docs, choices))
        body, content_type = render_artifact(first, 'quote.json')
        text = body.decode()
        self.assertEqual(json.loads(text), first)
        self.assertNotIn('never-export', text)
        self.assertNotIn('"mesh"', text)
        self.assertFalse(first['engineering_approved'])
        self.assertFalse(first['business_approved'])
        self.assertTrue(first['simulated'])
        self.assertEqual(first['status'], 'pending_review')
        self.assertIn('application/json', content_type)

    def test_html_and_csv_escape_names_and_preserve_weight_and_missing_cost(self):
        doc = document([solid(1, name='=SUM(1,1)'), solid(2, definition='bad', name='<script>alert(1)</script>', valid=False)], name='a<&>.stp')
        result = calculate_batch([doc], settings())
        result['name'] = '<img src=x onerror=alert(1)>'
        body, content_type = render_artifact(result, 'quote.html')
        text = body.decode()
        self.assertIn('text/html', content_type)
        self.assertNotIn('<script>', text)
        self.assertNotIn('<img src=x', text)
        self.assertIn('&lt;script&gt;', text)
        self.assertIn('&lt;img', text)
        self.assertIn('模拟报价草稿', text)
        self.assertIn('未计价，不代表免费', text)
        self.assertIn('不含运费', text)
        self.assertIn('kg', text)
        for filename in ('bom.csv', 'cost.csv'):
            body, content_type = render_artifact(result, filename)
            rows = list(csv.DictReader(io.StringIO(body.decode('utf-8-sig'))))
            self.assertIn('text/csv', content_type)
            self.assertEqual(rows[0]['物料名称'], "'=SUM(1,1)")
            self.assertEqual(rows[0]['单件预估净重_kg'], '7.85')
            self.assertEqual(rows[1]['订单预估净重_kg'], '23.55')
            if filename == 'cost.csv':
                self.assertEqual(rows[1]['报价金额_CNY'], '')
        with self.assertRaises(ValueError):
            render_artifact(result, '../../other')

    def test_numbered_custom_parts_stay_make_while_standard_fasteners_stay_buy(self):
        custom_names = ('M8-支架', 'M10-连接板', 'M8-01', 'M8-100x50',
                        'M6_盖板.stp', 'GB-01', 'GB-盖板', '螺母连接板', '螺栓安装支架')
        for part_name in custom_names:
            with self.subTest(part_name=part_name):
                line = calculate_batch([document([solid(1, name=part_name)])], settings())['lines'][0]
                self.assertEqual((line['quantity_per_set'], line['quantity_total']), (1, 3))
                self.assertEqual(line['mode'], 'make')
                self.assertTrue(line['priced'])
                self.assertEqual(line['purchase_cost'], '0.00')
                self.assertEqual(line['material_cost'], '166.24')
        fastener_names = ('M4x20', 'm4x20', 'M4×20', 'm4×20', 'M4*20', 'M2.5x8', 'M8x1.25x25',
                          'CLS-M6-2', 'CLSS-M4-1', 'DIN 912', 'ISO 7380', 'GB/T 70.1', 'GB 5783',
                          '内六角螺钉', '六角螺母', '铆螺母')
        for part_name in fastener_names:
            with self.subTest(part_name=part_name):
                line = calculate_batch([document([solid(1, name=part_name, volume=1000)])], settings())['lines'][0]
                self.assertEqual(line['mode'], 'buy')
                self.assertTrue(line['priced'])
                self.assertEqual(line['purchase_cost'], '2.40')
                self.assertIsNone(line['material_usage_kg'])

    def test_supported_missing_placeholder_and_generic_materials_keep_configured_adoption(self):
        from batch_material_prices import VERSION as MARKET_VERSION
        for grade, profile, density, net_kg in (
                ('Q235', 'carbon_steel', '7850', '7.85'),
                ('304', 'ss304', '7930', '7.93'),
                ('316L', 'ss316', '7980', '7.98'),
                ('5052', 'al5052', '2680', '2.68'),
                ('不锈钢/SUS304', 'ss304', '7930', '7.93')):
            with self.subTest(grade=grade):
                body = solid(1, grade=grade)
                body['material'] = {'status': 'candidate', 'value': grade,
                    'entries': [{'name': grade, 'description': '', 'material_label': '0:1:2',
                                 'assignment_label': '0:1:1', 'scope': 'definition'}],
                    'reason': 'CAD assignment', 'warnings': []}
                line = calculate_batch([document([body])], settings(material_profile='carbon_steel'))['lines'][0]
                self.assertEqual(line['material_profile'], profile)
                self.assertEqual(line['density_kg_m3'], density)
                self.assertEqual(line['estimated_net_weight_kg'], net_kg)
                self.assertEqual(line['confidence'], 'cad_material')
                self.assertTrue(line['priced'])
        spcc_choices = settings(order_sets=1, rate_profile=MARKET_VERSION, material_pricing={
            'vat_rate_percent': '13', 'confirmed': True,
            'rows': {'spcc': {'rate': '3.61', 'tax_included': True, 'source_kind': 'market_reference',
                              'reference_id': 'FS-SPCC-CRC-20261105', 'source_text': '', 'quote_date': None}}})
        spcc_line = calculate_batch([document([solid(1, grade='SPCC')])], spcc_choices)['lines'][0]
        self.assertEqual(spcc_line['material_profile'], 'spcc')
        self.assertTrue(spcc_line['priced'])
        fallback_materials = (
            ({'status': 'not_found', 'value': None}, None),
            ({'status': 'unresolved', 'value': None, 'entries': [], 'reason': 'No material', 'warnings': []}, None),
            ({'status': 'candidate', 'value': 'COMPANY'}, None),
            ({'status': 'unresolved', 'value': None,
              'entries': [{'name': 'PTC_MASTER_MATERIAL', 'description': '', 'material_label': '0:1:2',
                           'assignment_label': '0:1:1', 'scope': 'definition'}],
              'reason': 'Template field', 'warnings': []}, None),
            ({'status': 'candidate', 'value': 'Steel'}, 'Steel'),
        )
        for mat, expected_raw in fallback_materials:
            with self.subTest(material=mat):
                body = solid(1)
                body['material'] = mat
                line = calculate_batch([document([body])], settings(material_profile='ss304'))['lines'][0]
                self.assertEqual(line['material_raw'], expected_raw)
                self.assertEqual(line['material_profile'], 'ss304')
                self.assertEqual(line['density_kg_m3'], '7930')
                self.assertEqual(line['confidence'], 'assumed_material')
                self.assertTrue(line['priced'])

    def test_explicit_unsupported_materials_remain_pending_even_with_manual_carbon_price(self):
        from batch_material_prices import VERSION as MARKET_VERSION
        manual_carbon = settings(order_sets=2, rate_profile=MARKET_VERSION, material_profile='carbon_steel',
            demo_confirmed=True, material_pricing={
                'vat_rate_percent': '13', 'confirmed': True,
                'rows': {'carbon_steel': {'rate': '6.5', 'tax_included': False, 'source_kind': 'manual',
                                          'reference_id': None, 'source_text': '本单碳钢采用价', 'quote_date': '2026-11-06'}}})
        cases = []
        for grade in ('AL6061', 'POM', 'H62'):
            scalar_body = solid(1, grade=grade)
            entry_body = solid(1)
            entry_body['material'] = {'status': 'candidate', 'value': grade,
                'entries': [{'name': grade, 'description': '', 'material_label': '0:1:2',
                             'assignment_label': '0:1:1', 'scope': 'definition'}],
                'reason': 'CAD assignment', 'warnings': []}
            cases.extend([(grade, scalar_body), (grade, entry_body)])
        placeholder_desc = solid(1)
        placeholder_desc['material'] = {'status': 'unresolved', 'value': None,
            'entries': [{'name': 'PTC_MASTER_MATERIAL', 'description': 'POM', 'material_label': '0:1:2',
                         'assignment_label': '0:1:1', 'scope': 'definition'}],
            'reason': 'Template name with description', 'warnings': []}
        cases.append(('POM', placeholder_desc))
        for expected_raw, body in cases:
            for choice in (settings(material_profile='carbon_steel', demo_confirmed=True), manual_carbon):
                with self.subTest(raw=expected_raw, rate_profile=choice['rate_profile']):
                    result = calculate_batch([document([copy.deepcopy(body)])], choice)
                    line = result['lines'][0]
                    self.assertEqual(line['material_raw'], expected_raw)
                    self.assertIsNone(line['material_profile'])
                    self.assertIsNone(line['density_kg_m3'])
                    self.assertIsNone(line['material_rate'])
                    self.assertNotIn('material_price_snapshot', line)
                    self.assertIsNone(line['estimated_net_weight_kg'])
                    self.assertIsNone(line['estimated_set_net_weight_kg'])
                    self.assertIsNone(line['estimated_total_net_weight_kg'])
                    self.assertIsNone(line['material_usage_kg'])
                    self.assertIsNone(line['material_cost'])
                    self.assertIsNone(line['total_cost'])
                    self.assertIsNone(line['total_price'])
                    self.assertEqual(line['confidence'], 'unavailable')
                    self.assertFalse(line['priced'])
                    self.assertIsNone(result['totals']['total_price'])
                    self.assertIsNone(result['weight_summary']['estimated_total_net_weight_kg'])
                    self.assertIsNone(result['weight_summary']['known_total_net_weight_kg'])
                    self.assertEqual(result['weight_summary']['missing_estimated_lines'], 1)
                    html_page = render_artifact(result, 'quote.html')[0].decode()
                    self.assertIn(expected_raw, html_page)

    def test_conflicting_mixed_and_incomplete_native_material_entries_never_adopt_fallback(self):
        q235_pom_entries = solid(1)
        q235_pom_entries['material'] = {'status': 'unresolved', 'value': None,
            'entries': [
                {'name': 'Q235', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'POM', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ], 'reason': 'Conflicting names', 'warnings': []}
        pom_h62_entries = solid(1)
        pom_h62_entries['material'] = {'status': 'unresolved', 'value': None,
            'entries': [
                {'name': 'POM', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'H62', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ], 'reason': 'Conflicting names', 'warnings': []}
        warned_incomplete = solid(1)
        warned_incomplete['material'] = {'status': 'unresolved', 'value': None, 'entries': [],
            'reason': 'Truncated attribute', 'warnings': ['材料原文超出长度限制']}
        inherited_only = solid(1)
        inherited_only['material'] = {'status': 'unresolved', 'value': None,
            'entries': [{'name': 'POM', 'description': '', 'material_label': '0:1:2',
                         'assignment_label': '0:1:0', 'scope': 'inherited'}],
            'reason': 'Parent label only', 'warnings': []}
        blank_name = solid(1)
        blank_name['material'] = {'status': 'unresolved', 'value': None,
            'entries': [{'name': '', 'description': 'POM', 'material_label': '0:1:2',
                         'assignment_label': '0:1:1', 'scope': 'definition'}],
            'reason': 'Blank material name', 'warnings': []}
        mixed_known_unsupported = [
            solid(1, 'part/solid-1', ['root', '1'], grade='Q235'),
            solid(2, 'part/solid-1', ['root', '2'], grade='POM'),
        ]
        mixed_known_missing = [
            solid(1, 'part/solid-1', ['root', '1'], grade='SUS304'),
            solid(2, 'part/solid-1', ['root', '2'], grade=None),
        ]
        for bodies in ([q235_pom_entries], [pom_h62_entries], [warned_incomplete],
                       [inherited_only], [blank_name], mixed_known_unsupported, mixed_known_missing):
            with self.subTest(bodies=bodies):
                result = calculate_batch([document(copy.deepcopy(bodies))], settings(material_profile='carbon_steel'))
                line = result['lines'][0]
                self.assertIsNone(line['material_profile'])
                self.assertIsNone(line['density_kg_m3'])
                self.assertIsNone(line['material_rate'])
                self.assertIsNone(line['estimated_net_weight_kg'])
                self.assertIsNone(line['total_price'])
                self.assertFalse(line['priced'])
                self.assertIsNone(result['totals']['total_price'])
        conflict_line = calculate_batch([document([q235_pom_entries])], settings())['lines'][0]
        self.assertIn('Q235', conflict_line['material_raw'])
        self.assertIn('POM', conflict_line['material_raw'])

    def test_unconfigured_grade_suffixes_and_dimension_text_never_claim_supported_cad_material(self):
        for grade in ('SUS304H', '316Ti', 'SUS310S'):
            scalar_body = solid(1, grade=grade)
            entry_body = solid(1)
            entry_body['material'] = {'status': 'candidate', 'value': grade,
                'entries': [{'name': grade, 'description': '', 'material_label': '0:1:2',
                             'assignment_label': '0:1:1', 'scope': 'definition'}],
                'reason': 'CAD assignment', 'warnings': []}
            for body in (scalar_body, entry_body):
                with self.subTest(grade=grade, entries='entries' in body['material']):
                    result = calculate_batch([document([copy.deepcopy(body)])], settings(material_profile='carbon_steel'))
                    line = result['lines'][0]
                    self.assertEqual(line['material_raw'], grade)
                    self.assertIsNone(line['material_profile'])
                    self.assertIsNone(line['density_kg_m3'])
                    self.assertIsNone(line['estimated_net_weight_kg'])
                    self.assertEqual(line['confidence'], 'unavailable')
                    self.assertFalse(line['priced'])
                    self.assertIsNone(result['totals']['total_price'])
        for generic_dim in ('Steel plate 304 x 200', 'Carbon steel sheet 5052 x 1000 x 2mm'):
            scalar_dim = solid(1, grade=generic_dim)
            entry_dim = solid(1)
            entry_dim['material'] = {'status': 'candidate', 'value': generic_dim,
                'entries': [{'name': generic_dim, 'description': '', 'material_label': '0:1:2',
                             'assignment_label': '0:1:1', 'scope': 'definition'}],
                'reason': 'CAD assignment', 'warnings': []}
            for body in (scalar_dim, entry_dim):
                with self.subTest(generic_dim=generic_dim, entries='entries' in body['material']):
                    line = calculate_batch([document([copy.deepcopy(body)])], settings(material_profile='carbon_steel'))['lines'][0]
                    self.assertEqual(line['material_raw'], generic_dim)
                    self.assertEqual(line['material_profile'], 'carbon_steel')
                    self.assertEqual(line['confidence'], 'assumed_material')
                    self.assertNotEqual(line['confidence'], 'cad_material')
        stainless_dim = solid(1)
        stainless_dim['material'] = {'status': 'candidate', 'value': 'Stainless steel plate 304 x 200',
            'entries': [{'name': 'Stainless steel plate 304 x 200', 'description': '',
                         'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'}],
            'reason': 'CAD assignment', 'warnings': []}
        stainless_dim_line = calculate_batch([document([stainless_dim])], settings(material_profile='carbon_steel'))['lines'][0]
        self.assertIsNone(stainless_dim_line['material_profile'])
        self.assertNotEqual(stainless_dim_line['confidence'], 'cad_material')
        self.assertFalse(stainless_dim_line['priced'])

    def test_same_family_generic_name_with_supported_description_grade_adopts_without_washing_conflicts(self):
        complementary = (
            ('Stainless Steel', 'SUS304', 'ss304', '7930', '7.93', 'SUS304'),
            ('不锈钢', 'Material grade: 316L', 'ss316', '7980', '7.98', '316L'),
            ('Steel', 'SUS304', 'ss304', '7930', '7.93', 'SUS304'),
            ('钢材', 'SUS304', 'ss304', '7930', '7.93', 'SUS304'),
            ('Steel', 'Q235', 'carbon_steel', '7850', '7.85', 'Q235'),
            ('Aluminium', '5052', 'al5052', '2680', '2.68', '5052'),
            ('Aluminum Alloy', '5052-H32', 'al5052', '2680', '2.68', '5052-H32'),
        )
        for name, desc, expected_profile, density, net_kg, expected_desc_token in complementary:
            with self.subTest(name=name, description=desc):
                body = solid(1)
                body['material'] = {'status': 'candidate', 'value': name,
                    'entries': [{'name': name, 'description': desc, 'material_label': '0:1:2',
                                 'assignment_label': '0:1:1', 'scope': 'definition'}],
                    'reason': 'CAD assignment', 'warnings': []}
                line = calculate_batch([document([body])], settings(material_profile='carbon_steel'))['lines'][0]
                self.assertEqual(line['material_profile'], expected_profile)
                self.assertEqual(line['density_kg_m3'], density)
                self.assertEqual(line['estimated_net_weight_kg'], net_kg)
                self.assertEqual(line['confidence'], 'cad_material')
                self.assertTrue(line['priced'])
                self.assertIn(name, line['material_raw'])
                self.assertIn(expected_desc_token, line['material_raw'])
        blocked_pairs = (
            ('Stainless Steel', '5052'),
            ('Aluminium', 'SUS304'),
            ('Carbon Steel', 'SUS304'),
            ('碳钢', 'SUS304'),
            ('Mild Steel', 'SUS304'),
            ('Steel', '5052'),
            ('Steel', 'AL5052'),
            ('POM', 'SUS304'),
            ('H62', 'Q235'),
            ('AL6061', '5052'),
            ('SUS304H', 'SUS304'),
            ('Stainless Steel', ''),
            ('Aluminium', ''),
        )
        for name, desc in blocked_pairs:
            with self.subTest(blocked_name=name, blocked_desc=desc):
                body = solid(1)
                body['material'] = {'status': 'candidate', 'value': name,
                    'entries': [{'name': name, 'description': desc, 'material_label': '0:1:2',
                                 'assignment_label': '0:1:1', 'scope': 'definition'}],
                    'reason': 'CAD assignment', 'warnings': []}
                result = calculate_batch([document([body])], settings(material_profile='carbon_steel'))
                line = result['lines'][0]
                self.assertIsNone(line['material_profile'])
                self.assertIsNone(line['estimated_net_weight_kg'])
                self.assertFalse(line['priced'])
                self.assertIsNone(result['totals']['total_price'])
        for valid_stainless in ('Stainless Steel 304', 'Stainless-Steel 304', 'Stainless_Steel 304'):
            entry_body = solid(1)
            entry_body['material'] = {'status': 'candidate', 'value': valid_stainless,
                'entries': [{'name': valid_stainless, 'description': '', 'material_label': '0:1:2',
                             'assignment_label': '0:1:1', 'scope': 'definition'}],
                'reason': 'CAD assignment', 'warnings': []}
            for body in (solid(1, grade=valid_stainless), entry_body):
                with self.subTest(valid_stainless=valid_stainless, entries='entries' in body['material']):
                    line = calculate_batch([document([body])], settings(material_profile='carbon_steel'))['lines'][0]
                    self.assertEqual(line['material_raw'], valid_stainless)
                    self.assertEqual(line['material_profile'], 'ss304')
                    self.assertEqual(line['density_kg_m3'], '7930')
                    self.assertEqual(line['confidence'], 'cad_material')
                    self.assertTrue(line['priced'])
        for conflicting_text in ('Carbon-Steel 304', 'Mild-Steel SUS304', 'Carbon Steel Stainless-Steel 304',
                                 '碳钢 SUS304', 'Stainless-Steel Q235', 'Stainless-Steel SUS304H'):
            with self.subTest(conflicting_text=conflicting_text):
                body = solid(1)
                body['material'] = {'status': 'candidate', 'value': conflicting_text,
                    'entries': [{'name': conflicting_text, 'description': '', 'material_label': '0:1:2',
                                 'assignment_label': '0:1:1', 'scope': 'definition'}],
                    'reason': 'CAD assignment', 'warnings': []}
                result = calculate_batch([document([body])], settings(material_profile='carbon_steel'))
                self.assertIsNone(result['lines'][0]['material_profile'])
                self.assertFalse(result['lines'][0]['priced'])
                self.assertIsNone(result['totals']['total_price'])

    def test_equivalent_whole_solid_grade_aliases_adopt_while_real_conflicts_and_partial_scopes_block(self):
        alias_body = solid(1)
        alias_body['material'] = {'status': 'unresolved', 'value': None,
            'entries': [
                {'name': 'SS304', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'SUS304', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ], 'reason': 'Distinct raw material strings', 'warnings': []}
        original = copy.deepcopy(alias_body)
        result = calculate_batch([document([alias_body])], settings(material_profile='carbon_steel'))
        self.assertEqual(alias_body, original)
        line = result['lines'][0]
        self.assertEqual(line['material_profile'], 'ss304')
        self.assertEqual(line['density_kg_m3'], '7930')
        self.assertEqual(line['estimated_net_weight_kg'], '7.93')
        self.assertEqual(line['confidence'], 'cad_material')
        self.assertTrue(line['priced'])
        self.assertIn('SS304', line['material_raw'])
        self.assertIn('SUS304', line['material_raw'])
        al_alias = solid(1)
        al_alias['material'] = {'status': 'unresolved', 'value': None,
            'entries': [
                {'name': 'AL5052', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': '铝合金5052', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ], 'reason': 'Distinct raw material strings', 'warnings': []}
        al_line = calculate_batch([document([al_alias])], settings(material_profile='carbon_steel'))['lines'][0]
        self.assertEqual(al_line['material_profile'], 'al5052')
        self.assertEqual(al_line['confidence'], 'cad_material')
        self.assertTrue(al_line['priced'])
        non_equivalent_entries = (
            [
                {'name': 'SS304', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'SS316', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ],
            [
                {'name': '304', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': '304L', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ],
            [
                {'name': 'Q235', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'Q355', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ],
            [
                {'name': 'Steel', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'Aluminum', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:4', 'scope': 'occurrence'},
            ],
            [
                {'name': 'SS304', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:5', 'scope': 'subshape'},
                {'name': 'SUS304', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:6', 'scope': 'subshape'},
            ],
            [
                {'name': 'Stainless Steel', 'description': '', 'material_label': '0:1:2', 'assignment_label': '0:1:1', 'scope': 'definition'},
                {'name': 'SUS304', 'description': '', 'material_label': '0:1:3', 'assignment_label': '0:1:0', 'scope': 'inherited'},
            ],
        )
        for entries in non_equivalent_entries:
            with self.subTest(entries=entries):
                body = solid(1)
                body['material'] = {'status': 'unresolved', 'value': None,
                                    'entries': entries, 'reason': 'Unresolved entries', 'warnings': []}
                blocked = calculate_batch([document([body])], settings(material_profile='carbon_steel'))
                blocked_line = blocked['lines'][0]
                self.assertIsNone(blocked_line['material_profile'])
                self.assertIsNone(blocked_line['estimated_net_weight_kg'])
                self.assertFalse(blocked_line['priced'])
                self.assertIsNone(blocked['totals']['total_price'])


if __name__ == '__main__':
    unittest.main()
