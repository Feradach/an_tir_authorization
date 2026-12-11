from datetime import date, timedelta
from importlib.util import find_spec
from unittest import skipUnless
from urllib.parse import parse_qs

from django.urls import reverse

from authorizations.models import Authorization, Sanction, WeaponStyle
from authorizations.tests.test_additional import AdditionalCoverageBase


@skipUnless(find_spec('playwright'), 'Install requirements-browser.txt to run the browser regression test.')
class AuthorizationPickerBrowserTests(AdditionalCoverageBase):
    def test_multi_select_submits_all_styles_and_reports_the_rejected_style(self):
        from playwright.sync_api import sync_playwright

        marshal_user, marshal = self.make_person('picker_marshal', 'Picker Marshal')
        self.grant_authorization(marshal, self.style_sm_armored)
        fighter_user, fighter = self.make_person('picker_fighter', 'Picker Fighter')
        two_handed = WeaponStyle.objects.create(name='Two-Handed', discipline=self.discipline_armored)
        Sanction.objects.create(
            person=fighter,
            discipline=self.discipline_armored,
            style=self.style_polearm_armored,
            start_date=date.today(),
            end_date=date.today() + timedelta(days=30),
            issue_note='Style-specific sanction for the picker regression test.',
            issued_by=marshal_user,
        )
        self.client.force_login(marshal_user)
        fighter_path = reverse('fighter', kwargs={'person_id': fighter_user.id})
        styles_path = reverse('get_weapon_styles', kwargs={'discipline_id': self.discipline_armored.id})
        fighter_html = self.client.get(fighter_path).content
        styles_json = self.client.get(styles_path).content
        fixture_origin = 'http://antir-picker.test'
        fighter_url = fixture_origin + fighter_path
        styles_url = fixture_origin + styles_path

        # Serve responses from the Django test client and capture the browser's POST payload.
        def serve_test_response(route):
            request = route.request
            if request.url == fighter_url and request.method == 'GET':
                route.fulfill(content_type='text/html', body=fighter_html)
            elif request.url == styles_url and request.method == 'GET':
                route.fulfill(content_type='application/json', body=styles_json)
            elif request.url == fighter_url and request.method == 'POST':
                route.fulfill(content_type='text/html', body='Submission captured for the Django test client.')
            else:
                route.abort()

        style_ids = [str(style.id) for style in (self.style_weapon_armored, self.style_polearm_armored, two_handed)]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(service_workers='block')
                page.route('**/*', serve_test_response)
                page.goto(fighter_url)
                page.locator('#discipline-select').select_option(str(self.discipline_armored.id))
                picker = page.locator('#weapon-styles-select')
                picker.select_option(style_ids)

                cart = page.locator('#cart-container input[name="weapon_styles"]')
                self.assertCountEqual(cart.evaluate_all('(inputs) => inputs.map(input => input.value)'), style_ids)

                # A repeated selection must not duplicate rows, and a removed style can be selected again.
                picker.select_option(style_ids)
                self.assertEqual(cart.count(), len(style_ids))
                page.locator(f'.cart-item[data-style-id="{two_handed.id}"] button').click()
                self.assertEqual(cart.count(), len(style_ids) - 1)
                picker.select_option(str(two_handed.id))

                with page.expect_request(lambda request: request.url == fighter_url and request.method == 'POST') as form:
                    page.locator('#new_authorization_form button[type="submit"]').click()
                payload = form.value.post_data
            finally:
                browser.close()

        self.assertIsNotNone(payload)
        self.assertCountEqual(parse_qs(payload).get('weapon_styles', []), style_ids)
        response = self.client.post(
            fighter_path, data=payload, content_type='application/x-www-form-urlencoded', follow=True,
        )
        self.assertCountEqual(
            Authorization.objects.filter(person=fighter).values_list('style_id', 'status_id'),
            [
                (self.style_weapon_armored.id, self.status_needs_concurrence.id),
                (two_handed.id, self.status_needs_concurrence.id),
            ],
        )
        self.assertContains(response, 'Polearm (Armored Combat) was skipped.')
